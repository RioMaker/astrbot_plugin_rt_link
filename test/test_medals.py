"""两种来源共享勋章，使用隔离 SQLite 和合成账号，所有测试均可离线运行。"""

import asyncio
from pathlib import Path

import pytest
from test_sources import setup_services

from account_identity import BOT_OWNER_ID
from medals import MedalError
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
