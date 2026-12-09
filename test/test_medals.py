"""两种来源共享勋章，使用隔离 SQLite 和合成账号，所有测试均可离线运行。"""

import asyncio
import sqlite3
from pathlib import Path

import pytest
from test_sources import setup_services

import medal_art
from account_identity import BOT_OWNER_ID
from medals import MedalError, _initialize
from service import RATING_ALGORITHM_VERSION, RATING_CACHE_SCHEMA
from source_service import MultiSourceService
from storage import ScoreDatabase, load_charts


@pytest.fixture(scope="module")
def charts():
    return load_charts(
        Path(__file__).resolve().parents[1] / "resource/charts.v1.json.gz"
    )


@pytest.fixture
def system(tmp_path, charts):
    router, old_client, new_client = setup_services(tmp_path, charts)
    try:
        yield router, old_client, new_client
    finally:
        for service in router.services.values():
            service.db.close()


def definition(kind, threshold=0, **kwargs):
    return {
        "action": "create",
        "kind": kind,
        "name": kind,
        "description": "达成目标",
        "enabled": True,
        "threshold": threshold,
        "icon": kind,
        **kwargs,
    }


def restart(router):
    primary = router.services["kinoko"]
    path = primary.db.db_path
    primary.db.close()
    primary.db = ScoreDatabase(path)
    for service in router.services.values():
        service.alias_db = primary.db
    return MultiSourceService(router.services, router.selection_store)


async def owned(router, owner="qq"):
    return {row["id"]: row for row in await router.medals.owned(owner)}


def test_existing_awards_migrate_in_time_order_per_medal(tmp_path):
    db = ScoreDatabase(tmp_path / "legacy.db")
    try:
        with db.transaction() as conn:
            conn.executescript("""
                CREATE TABLE medals (id TEXT PRIMARY KEY, name TEXT, description TEXT,
                    kind TEXT, threshold NUMERIC, icon TEXT, enabled INTEGER);
                CREATE TABLE medal_awards (owner_id TEXT, medal_id TEXT, awarded_at TEXT,
                    PRIMARY KEY(owner_id,medal_id));
                CREATE INDEX idx_medal_awards_medal ON medal_awards(medal_id);
                INSERT INTO medals VALUES ('a','春','','event',0,'event',0),('b','秋','','event',0,'event',0);
                INSERT INTO medal_awards VALUES ('p','a','2026-10-03'),('q','a','2026-10-01'),
                    ('p','b','2026-10-03'),('r','a','2026-10-01');
            """)
        _initialize(db)
        _initialize(db)
        with db.transaction() as conn:
            animations = conn.execute(
                "SELECT medal_id,number FROM medal_animations ORDER BY number"
            )
            assert list(map(tuple, animations)) == [("a", 1), ("b", 2), ("bound", 3)]
            rows = conn.execute(
                "SELECT owner_id,medal_id,serial FROM medal_awards ORDER BY rowid"
            )
            assert list(map(tuple, rows)) == [
                ("p", "a", 3),
                ("q", "a", 1),
                ("p", "b", 1),
                ("r", "a", 2),
            ]
            assert (
                conn.execute("SELECT last_serial FROM medals WHERE id='a'").fetchone()[
                    0
                ]
                == 3
            )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO medal_awards VALUES ('z','a','2026-10-04',1)")
    finally:
        db.close()


def test_cached_animation_survives_restart_and_tracks_its_medal(system, monkeypatch):
    renders = []

    def render(icon, template):
        if icon == "rating":
            raise OSError("render failed")
        renders.append((icon, template))
        return icon.encode("ascii")

    monkeypatch.setattr(medal_art, "render_animation", render)

    async def run():
        router, _, _ = system
        medals = router.medals
        create = definition("event", name="太鼓祭")
        key = (await medals.manage(create))["id"]
        enable = {"action": "animation", "id": key, "template": "gold_toss"}
        await asyncio.gather(medals.manage(enable), medals.manage(enable))
        assert renders == [("event", "gold_toss")]
        assert await medals.cached_animation("2") == b"event"
        assert set(await owned(router)) == {"bound"}
        with pytest.raises(MedalError, match="还没有获得"):
            await medals.player_animation("2", "qq")
        await medals.manage({"action": "grant", "id": key})
        assert await medals.player_animation("2", "qq") == b"event"
        update = {**create, "action": "update", "id": key, "name": "冬日祭"}
        with pytest.raises(OSError, match="render failed"):
            await medals.manage({**update, "icon": "rating"})
        assert (await medals.catalog())[1]["name"] == "太鼓祭"
        assert await medals.cached_animation("2") == b"event"
        await medals.manage(update)
        assert renders == [("event", "gold_toss")]
        await medals.manage({**update, "icon": "sync"})

        medals = restart(router).medals
        row = (await medals.catalog())[1]
        assert (row["name"], row["number"], row["animation_template"]) == (
            "冬日祭",
            "2",
            "gold_toss",
        )
        assert await medals.cached_animation("2") == b"sync"
        assert await medals.player_animation("2", "qq") == b"sync"
        await medals.manage({**enable, "template": ""})
        with pytest.raises(MedalError, match="尚未配置"):
            await medals.cached_animation("2")
        await medals.manage({"action": "delete", "id": key})
        with pytest.raises(MedalError, match="没有编号"):
            await medals.cached_animation("2")
        await medals.manage(create)
        assert [row["number"] for row in await medals.catalog()] == ["1", "3"]
        assert renders == [("event", "gold_toss"), ("sync", "gold_toss")]

    asyncio.run(run())


def test_old_animation_cache_upgrades_with_the_same_playback_numbers(
    system, monkeypatch
):
    load = medal_art.render_animation
    expected = load("event", "gold_toss")
    loads = []

    def render(icon, template):
        loads.append((icon, template))
        return load(icon, template)

    monkeypatch.setattr(medal_art, "render_animation", render)

    async def run():
        router, _, _ = system
        medals = router.medals
        first, second = [
            (await medals.manage(definition("event", name=name)))["id"]
            for name in ("春祭", "秋祭")
        ]
        with medals.db.transaction() as conn:
            conn.execute(
                "UPDATE medal_animations SET template='gold_flip', gif=? "
                "WHERE medal_id IN (?, ?)",
                (b"legacy", first, second),
            )
        router = restart(router)
        rows = await router.medals.catalog()
        assert [(row["number"], row["animation_template"]) for row in rows] == [
            ("1", ""),
            ("2", "gold_toss"),
            ("3", "gold_toss"),
        ]
        assert await router.medals.cached_animation("2") == expected
        assert await router.medals.cached_animation("3") == expected
        router = restart(router)
        assert await router.medals.cached_animation("2") == expected
        assert loads == [("event", "gold_toss")]

    asyncio.run(run())


def test_serial_is_per_definition_and_never_reused(system):
    async def run():
        router, _, _ = system
        await router.medals.backfill()
        assert (await owned(router))["bound"]["serial"] == 1
        await router.bind("player2", "tk_test", "001234")
        await router.bind_sakura("qq", "x" * 48)
        assert (await owned(router, "player2"))["bound"]["serial"] == 2
        first, second = [
            (await router.medals.manage(definition("event", name=name)))["id"]
            for name in ("春", "秋")
        ]
        grant = {"action": "grant", "id": first}
        await asyncio.gather(*(router.medals.manage(grant) for _ in range(3)))
        await router.bind("player3", "tk_test", "001234")
        await router.medals.manage(grant)
        await router.medals.manage({"action": "grant", "id": second})
        for i, owner in enumerate(("qq", "player2", "player3"), 1):
            awards = await owned(router, owner)
            assert [awards[key]["serial"] for key in ("bound", first, second)] == [
                i
            ] * 3
        await router.medals.manage({"action": "revoke", "id": first})
        router = restart(router)
        await router.medals.manage(grant)
        assert (await owned(router))[first]["serial"] == 4
        assert (await owned(router))[second]["serial"] == 1
        task = (await router.medals.manage(definition("sync", 1)))["id"]
        await asyncio.gather(
            *(router.medals.after_sync(f"user{i}", 1) for i in range(32))
        )
        serials = [(await owned(router, f"user{i}"))[task]["serial"] for i in range(32)]
        assert sorted(serials) == list(range(1, 33))

    asyncio.run(run())


def test_binding_backfill_revoke_and_delete_survive_restart(system):
    async def run():
        router, old, new = system
        assert await router.medals.backfill() == 1
        assert await router.medals.backfill() == 0
        original = await owned(router)
        assert set(original) == {"bound"}
        assert original["bound"]["name"] == "初次连结"
        assert not (await router.bind("bad", "wrong", "001234"))[0]
        assert not await owned(router, "bad")
        assert old.calls == new.calls == 0
        assert (await router.bind_sakura("qq", "s" * 48))[0]
        assert (await router.bind_sakura(BOT_OWNER_ID, "b" * 48))[0]
        assert await owned(router) == original
        assert not await owned(router, BOT_OWNER_ID)
        assert (await router.medals.catalog())[0]["holder_count"] == 1

        assert (await router.medals.manage({"action": "revoke", "id": "bound"}))[
            "affected"
        ] == 1
        router = restart(router)
        assert not await router.medals.backfill()
        assert not await owned(router)
        assert (await router.bind("qq", "tk_test", "001234"))[0]
        assert not await owned(router)
        assert (await router.medals.manage({"action": "grant", "id": "bound"}))[
            "affected"
        ] == 1
        assert "bound" in await owned(router)
        await router.medals.manage({"action": "delete", "id": "bound"})
        router = restart(router)
        assert not await router.medals.backfill()
        assert not await owned(router)
        assert not await router.medals.catalog()
        with pytest.raises(MedalError):
            await router.medals.manage({"action": "grant", "id": "bound"})

    asyncio.run(run())


def test_single_player_revoke_survives_automatic_awards_and_restart(
    system, monkeypatch
):
    monkeypatch.setattr(medal_art, "render_animation", lambda icon, _: icon.encode())

    async def run():
        router, _, _ = system
        assert await router.medals.backfill() == 1
        assert (await router.bind("other", "tk_test", "001234"))[0]
        sync = (await router.medals.manage(definition("sync", 1)))["id"]
        await router.medals.manage(
            {"action": "animation", "id": "bound", "template": "gold_toss"}
        )
        for owner in ("qq", "other"):
            await router.medals.after_sync(owner, None)
            assert await router.medals.player_animation("1", owner) == b"bound"
        other_awards = await owned(router, "other")

        for medal_id in ("bound", sync):
            revoke = {"action": "revoke_user", "id": medal_id, "owner_id": "qq"}
            assert (await router.medals.manage(revoke))["affected"] == 1
            assert (await router.medals.manage(revoke))["affected"] == 0
        with pytest.raises(MedalError, match="还没有获得"):
            await router.medals.player_animation("1", "qq")
        assert await router.medals.player_animation("1", "other") == b"bound"

        router = restart(router)
        assert await router.medals.backfill() == 0
        assert (await router.bind_sakura("qq", "s" * 48))[0]
        await router.medals.after_sync("qq", None)
        for medal_id in ("bound", sync):
            result = await router.medals.manage({"action": "grant", "id": medal_id})
            assert result["affected"] == 0
        assert not await owned(router)
        assert await owned(router, "other") == other_awards
        assert all(medal["enabled"] for medal in await router.medals.catalog())

        await router.medals.manage(
            {"action": "grant_user", "id": "bound", "owner_id": "qq"}
        )
        assert (await owned(router))["bound"]["serial"] == 3
        assert await router.medals.player_animation("1", "qq") == b"bound"
        await router.medals.manage({"action": "delete", "id": sync})
        with router.medals.db.transaction() as conn:
            assert not conn.execute("SELECT 1 FROM medal_revocations").fetchall()

    asyncio.run(run())


def test_event_snapshot_is_global_and_unbinding_preserves_awards(system):
    async def run():
        router, _, _ = system
        assert (await router.bind_sakura("qq", "x" * 48))[0]
        ok, message = await router.bind("other", "tk_test", "001234")
        assert ok and "/勋章" in message
        assert (await router.unbind("other"))[0]
        assert "bound" in await owned(router, "other")
        assert (await router.bind_sakura("new", "x" * 48))[0]
        key = (await router.medals.manage(definition("event")))["id"]
        assert key not in await owned(router)
        results = await asyncio.gather(
            *(router.medals.manage({"action": "grant", "id": key}) for _ in range(5))
        )
        assert sum(r["affected"] for r in results) == 2
        assert key not in await owned(router, "other")
        assert (await router.bind_sakura("later", "s" * 48))[0]
        assert key not in await owned(router, "later")
        first = (await owned(router))[key]["awarded_at"]
        await router.medals.manage(
            definition("event", action="update", id=key, name="新名称", icon="sync")
        )
        updated = (await owned(router))[key]
        assert updated["name"] == "新名称" and updated["icon"] == "sync"
        assert updated["awarded_at"] == first
        assert (await router.unbind("new"))[0]
        assert key in await owned(router, "new")
        assert (await router.medals.manage({"action": "revoke", "id": key}))[
            "affected"
        ] == 2
        assert key not in await owned(router, "new")

    asyncio.run(run())


def test_successful_sync_counts_once_per_refresh_across_sources(system):
    async def run():
        router, old, _ = system
        sync = (await router.medals.manage(definition("sync", 2)))["id"]
        rating = (await router.medals.manage(definition("rating", 0.01)))["id"]
        high = (await router.medals.manage(definition("rating", 99999)))["id"]
        old.fail = True
        assert not (await router.force_update("qq"))[0]
        old.fail = False
        assert (await router.force_update("qq"))[0]
        calls = old.calls
        await router.get_rating_text("qq")
        assert old.calls == calls
        assert set(await owned(router)) == {"bound", rating}
        assert (await router.bind_sakura("qq", "s" * 48))[0]
        assert (await router.manage_source("qq", "sakura", "sync"))[0]
        assert set(await owned(router)) == {"bound", rating, sync}
        assert (await router.medals.manage({"action": "grant", "id": high}))[
            "affected"
        ] == 0
        await router.medals.manage({"action": "revoke", "id": sync})
        router = restart(router)
        assert (await router.force_update("qq"))[0]
        assert sync not in await owned(router)
        assert (await router.medals.manage({"action": "grant", "id": sync}))[
            "affected"
        ] == 1
        assert sync in await owned(router)

    asyncio.run(run())


def test_manual_rating_grant_checks_current_identity_and_cache_only(system):
    async def run():
        router, old, new = system
        primary = router.services["kinoko"]
        binding = await primary._binding("qq")
        await primary.store.save(
            {
                owner: binding
                for owner in ("qq", "low", "old", "bad", "missing", "invalid")
            }
        )
        key = (await router.medals.manage(definition("rating", 13.50)))["id"]
        cache = {
            "summary": {"rating": 13.499},
            "meta": {"playerId": "001234", "server": "cn"},
            "ratingAlgorithmVersion": RATING_ALGORITHM_VERSION,
            "_cacheSchema": RATING_CACHE_SCHEMA,
        }
        primary.db.put_rating_cache("qq", cache)
        primary.db.put_rating_cache("low", {**cache, "summary": {"rating": 13.49}})
        primary.db.put_rating_cache(
            "old", {**cache, "meta": {"playerId": "9999", "server": "cn"}}
        )
        primary.db.put_rating_cache("bad", {**cache, "_cacheSchema": 0})
        primary.db.put_rating_cache("invalid", ["broken"])
        assert (await router.medals.manage({"action": "grant", "id": key}))[
            "affected"
        ] == 1
        assert key in await owned(router)
        assert old.calls == new.calls == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    "data",
    [
        {"action": "grant", "id": "bound", "owner": "qq"},
        {"action": "revoke", "id": []},
        definition("sync", True),
        definition("sync", 2.1),
        definition("rating", 0),
        definition("rating", 0.333),
        definition("rating", float("nan")),
        definition("rating", float("inf")),
        definition("event", 1),
        definition("event", name="  "),
        definition("event", icon="../../outside"),
        definition("event", enabled=1),
        definition("event", description="a" * 161),
        definition("event", name="x" * 33),
        definition("custom"),
    ],
)
def test_reject_invalid_management_requests(system, data):
    async def run():
        router, _, _ = system
        with pytest.raises(MedalError):
            await router.medals.manage(data)
        assert len(await router.medals.catalog()) == 1

    asyncio.run(run())


def test_automatic_sync_with_no_rated_scores_counts_once(system):
    async def run():
        router, old, _ = system
        old.data["data"]["songs"] = []
        sync = (await router.medals.manage(definition("sync", 1)))["id"]
        second = (await router.medals.manage(definition("sync", 2)))["id"]
        rating = (await router.medals.manage(definition("rating", 0.01)))["id"]
        await router.sync_bound_scores(
            asyncio.Event(), router.services["kinoko"]._logger
        )
        awards = await owned(router)
        assert sync in awards and second not in awards and rating not in awards

    asyncio.run(run())


def test_medal_write_failure_does_not_break_binding_or_score_sync(system):
    async def run():
        router, _, _ = system
        db = router.services["kinoko"].db
        with db.transaction() as conn:
            conn.execute(
                "CREATE TRIGGER reject_award BEFORE INSERT ON medal_awards BEGIN SELECT RAISE(ABORT,'locked'); END"
            )
        assert (await router.bind("other", "tk_test", "001234"))[0]
        assert await router.has_current_binding("other")
        key = (await router.medals.manage(definition("sync", 1)))["id"]
        assert (await router.force_update("other"))[0]
        assert db.get_rating_cache("other")
        with db.transaction() as conn:
            conn.execute("DROP TRIGGER reject_award")
        assert set(await owned(router, "other")) == {"bound"}
        assert (await router.medals.manage({"action": "grant", "id": key}))[
            "affected"
        ] == 0
        assert (await router.force_update("other"))[0]
        assert set(await owned(router, "other")) == {"bound", key}

    asyncio.run(run())
