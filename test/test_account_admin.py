"""Account isolation, legacy inventory, Dashboard auth and real AI tool routing."""

import asyncio
import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import mock_astrbot as mock
import pytest

from auto_sync import AUTO_SYNC_DEFAULTS, SyncProgress

mock.install()

from test_direct_query import event, plugin
from test_sources import setup_services

import main
import source_service
from account_admin import AccountAdmin, AdminAPI, AdminError
from account_identity import BOT_OWNER_ID, BindingChat, QQFriendNicknames
from api_client import KinokoAPIError
from leaderboards import LEADERBOARD_PLAN_DEFAULTS, LeaderboardPublisher
from service import RATING_ALGORITHM_VERSION, RATING_CACHE_SCHEMA, MemoryBindingsStore
from source_service import MultiSourceService
from storage import load_charts


@pytest.fixture(scope="module")
def charts():
    return load_charts(
        Path(__file__).resolve().parents[1] / "resource/charts.v1.json.gz"
    )


@pytest.fixture
def system(tmp_path, charts):
    router, kinoko, sakura = setup_services(tmp_path, charts)
    router.known_store = MemoryBindingsStore()
    yield router, AccountAdmin(router), kinoko, sakura
    for service in router.services.values():
        service.db.close()


def test_inventory_is_local_only_and_includes_unsynced_users(system):
    async def run():
        router, admin, kinoko, sakura = system
        data = await admin.users({})
        assert data["stats"] == {"total": 1, "bound": 1, "unbound": 0}
        row = data["items"][0]
        assert row["owner_id"] == "qq" and row["bound_sources"] == ["kinoko"]
        assert row["name"] == "qq" and row["sources"][0]["binding_origin"] is None
        assert row["rating"] is None and row["last_sync_at"] is None
        assert row["rating_state"] == "needs_sync"
        assert row["sources"][0]["player_id"] == "001234"
        assert kinoko.calls == sakura.calls == 0
        assert await router.current_source("qq") == "kinoko"
        assert "tk_test" not in json.dumps(data)

    asyncio.run(run())


def test_chat_binding_records_nickname_and_group_per_source(system, tmp_path):
    async def run():
        router, admin, _, _ = system
        star = plugin(router, tmp_path)
        star.binding_chat = BindingChat()
        requested_groups = []

        async def call_action(action, **params):
            assert action == "get_group_info"
            requested_groups.append(params)
            return {"status": "ok", "data": {"group_name": "太鼓练习群"}}

        async def command(owner, message, *, nickname="", group_id="", bot_id="100"):
            msg = mock.AstrMessageEvent(
                owner, not group_id, False, message,
                nickname=nickname, group_id=group_id, self_id=bot_id,
            )
            msg.bot = SimpleNamespace(call_action=call_action)
            return [result async for result in star.rtlink(msg)]

        assert await command("qq", "/rtlink bind", group_id="12345") == [
            main.BIND_PRIVATE_MESSAGE
        ]
        token = "s" * 48
        await command("other", f"/rtlink bind sakura {token}")
        await command("qq", "/rtlink bind tk_test 001234", bot_id="200")
        await command("qq", f"/rtlink bind sakura {token}", nickname="Taiko 玩家")
        assert requested_groups == [{"group_id": 12345, "self_id": "100"}]
        found = await admin.users({"q": "TAIKO"})
        row, = found["items"]
        assert (row["name"], row["owner_id"]) == ("Taiko 玩家", "qq")
        kinoko, sakura = row["sources"]
        assert kinoko["binding_origin"] == {"kind": "private", "group_id": "", "group_name": ""}
        group_origin = {"kind": "private", "group_id": "12345", "group_name": "太鼓练习群"}
        assert sakura["binding_origin"] == group_origin
        await command("qq", "/rtlink source", nickname="新昵称")
        await command("qq", "/rtlink unbind")
        row = await admin.account("qq")
        assert row["name"] == "新昵称"
        assert row["sources"][1]["binding_origin"] == group_origin
        assert token not in json.dumps(await router.known_store.load())
        await admin.perform({
            "owner_id": "qq", "source": "sakura", "action": "bind", "token": token,
        })
        row = await admin.account("qq")
        assert row["sources"][1]["binding_origin"] == {"kind": "dashboard"}
        assert requested_groups == [{"group_id": 12345, "self_id": "100"}]

    asyncio.run(run())


def test_existing_users_get_searchable_qq_friend_nicknames(system):
    async def run():
        router, _, _, _ = system
        await router.bind_sakura("123456", "s" * 48)
        await router.bind_sakura("654321", "s" * 48)
        calls = []

        async def call_action(action, **kwargs):
            calls.append((action, kwargs))
            return [{"user_id": 123456, "nickname": "小鼓", "remark": "我的备注"}]

        adapter = SimpleNamespace(
            meta=lambda: SimpleNamespace(name="aiocqhttp"),
            get_client=lambda: SimpleNamespace(call_action=call_action),
        )
        context = SimpleNamespace(platform_manager=SimpleNamespace(get_insts=lambda: [adapter]))
        admin = AccountAdmin(router, QQFriendNicknames(context))
        found = await admin.users({"q": "小鼓", "page_size": 1})
        assert found["total"] == 1 and found["items"][0]["owner_id"] == "123456"
        assert (await admin.account("123456"))["name"] == "小鼓"
        assert (await admin.account("654321"))["name"] == "654321"
        assert (await admin.users({"q": "我的备注"}))["total"] == 0
        assert calls == [("get_friend_list", {})]

    asyncio.run(run())


def test_multiple_sources_current_rating_and_readonly_refresh(system):
    async def run():
        router, admin, kinoko, sakura = system
        await router.force_update("qq")
        await router.bind_sakura("qq", "x" * 48)
        await router.force_update("qq")
        calls = kinoko.calls, sakura.calls
        data = await admin.users({})
        assert data["total"] == 1
        row = data["items"][0]
        assert row["bound_sources"] == ["kinoko", "sakura"]
        assert row["current_source"] == "sakura"
        assert (
            row["rating"]
            == router.services["sakura"].db.get_rating_cache("qq")["summary"]["rating"]
        )
        assert all(
            source["last_sync_at"] and source["rating"] is not None
            for source in row["sources"]
        )
        assert "apikey" not in json.dumps(data) and "x" * 48 not in json.dumps(data)
        assert calls == (kinoko.calls, sakura.calls)
        await admin.perform({"owner_id": "qq", "source": "kinoko", "action": "select"})
        row = await admin.account("qq")
        assert (
            row["rating"]
            == router.services["kinoko"].db.get_rating_cache("qq")["summary"]["rating"]
        )
        assert row["current_source"] == "kinoko"

    asyncio.run(run())


def test_bot_binding_is_separate_and_survives_router_restart(system):
    async def run():
        router, admin, _, _ = system
        user_binding = copy.deepcopy(await router.services["kinoko"]._binding("qq"))
        saved = await admin.perform(
            {
                "owner_id": BOT_OWNER_ID,
                "source": "kinoko",
                "action": "bind",
                "token": "tk_bot_synthetic",
                "player_id": "001234",
                "server": "cn",
            }
        )
        assert saved["account"]["is_bot"]
        await admin.perform(
            {
                "owner_id": BOT_OWNER_ID,
                "source": "sakura",
                "action": "bind",
                "token": "b" * 48,
            }
        )
        synced = await admin.perform(
            {"owner_id": BOT_OWNER_ID, "source": "sakura", "action": "sync"}
        )
        assert synced["account"]["rating"] is not None
        assert await router.services["kinoko"]._binding("qq") == user_binding
        assert router.services["sakura"].db.get_rating_cache("qq") is None
        assert (await admin.users({}))["total"] == 1
        assert "tk_bot_synthetic" not in json.dumps(
            synced
        ) and "b" * 48 not in json.dumps(synced)
        restarted = MultiSourceService(
            router.services, router.selection_store, router.known_store
        )
        assert await restarted.current_source(BOT_OWNER_ID) == "sakura"
        assert (await AccountAdmin(restarted).account(BOT_OWNER_ID))[
            "rating"
        ] == synced["account"]["rating"]
        await admin.perform(
            {"owner_id": BOT_OWNER_ID, "source": "kinoko", "action": "unbind"}
        )
        assert await router.services["kinoko"]._binding("qq") == user_binding
        assert await router.current_source(BOT_OWNER_ID) == "sakura"

    asyncio.run(run())


def test_unbound_inventory_includes_legacy_syncs_and_never_synced_bindings(system):
    async def run():
        router, admin, _, _ = system
        await router.bind("never-synced", "tk_test", "001234")
        await router.unbind("never-synced")
        db = router.services["kinoko"].db
        db.replace_scores(
            "legacy",
            "hiroba",
            [],
            game_player_id="legacy-player",
            server="cn",
            fetched_at="2026-10-01T00:00:00+00:00",
        )
        result = await admin.users({"status": "unbound"})
        assert result["stats"] == {"total": 3, "bound": 1, "unbound": 2}
        rows = {row["owner_id"]: row for row in result["items"]}
        assert rows["legacy"]["last_sync_at"] == "2026-10-01T00:00:00+00:00"
        assert rows["legacy"]["sources"][0]["player_id"] == "legacy-player"
        historical_search = await admin.users({"q": "LEGACY-PLAYER"})
        assert [row["owner_id"] for row in historical_search["items"]] == ["legacy"]
        assert rows["never-synced"]["sources"][0]["ever_bound"]
        assert rows["never-synced"]["last_sync_at"] is None
        assert rows["never-synced"]["rating"] is None
        assert "apikey" not in json.dumps(await router.known_store.load())

    asyncio.run(run())


def test_filters_and_pagination_exclude_bot_and_credentials(system):
    async def run():
        router, admin, _, _ = system
        await router.bind_sakura("second", "s" * 48)
        await router.bind_sakura(BOT_OWNER_ID, "b" * 48)
        assert (await admin.users({"source": "sakura"}))["total"] == 1
        assert (await admin.users({"q": "tk_test"}))["total"] == 0
        assert (await admin.users({"q": "001234"}))["total"] == 2
        page = await admin.users({"page_size": 1, "page": 2})
        assert page["total"] == 2 and len(page["items"]) == 1 and page["page"] == 2
        assert (await admin.users({"page": 100}))["page"] == 1
        for query in (
            {"page": "bad"},
            {"page_size": 0},
            {"source": "other"},
            {"status": "other"},
            {"q": "x" * 101},
        ):
            with pytest.raises(AdminError):
                await admin.users(query)

    asyncio.run(run())


def test_latest_sync_compares_timezones_and_uses_bound_server_default(system):
    async def run():
        router, admin, _, _ = system
        kinoko, sakura = router.services.values()
        bindings = await kinoko.store.load()
        del bindings["qq"]["server"]
        await kinoko.store.save(bindings)
        await router.bind_sakura("qq", "s" * 48)
        sakura_identity = await sakura._binding("qq")
        newer, older = "2026-10-01T05:00:00+00:00", "2026-10-01T12:00:00+08:00"
        kinoko.db.replace_scores(
            "qq", "hiroba", [], fetched_at=newer, game_player_id="001234", server="cn"
        )
        sakura.db.replace_scores(
            "qq",
            "sakura",
            [],
            fetched_at=older,
            game_player_id=sakura_identity["player_id"],
            server=sakura_identity["server"],
        )
        row = await admin.account("qq")
        assert row["last_sync_at"] == newer
        by_source = {entry["source"]: entry for entry in row["sources"]}
        assert by_source["kinoko"]["server"] == "cn"
        assert by_source["kinoko"]["last_sync_at"] == newer
        assert by_source["sakura"]["last_sync_at"] == older

    asyncio.run(run())


@pytest.mark.parametrize(
    "problem", ["identity", "algorithm", "schema", "nan", "cache", "meta", "summary"]
)
def test_mismatched_or_obsolete_rating_is_never_current(system, problem):
    async def run():
        router, admin, _, _ = system
        cache = {
            "meta": {"playerId": "001234", "server": "cn"},
            "summary": {"rating": 9.12},
            "ratingAlgorithmVersion": RATING_ALGORITHM_VERSION,
            "_cacheSchema": RATING_CACHE_SCHEMA,
            "profileSyncedAt": "2026-10-01T00:00:00+00:00",
        }
        if problem == "identity":
            cache["meta"]["playerId"] = "other"
        elif problem == "algorithm":
            cache["ratingAlgorithmVersion"] = "obsolete"
        elif problem == "schema":
            cache["_cacheSchema"] = -1
        elif problem == "nan":
            cache["summary"]["rating"] = float("nan")
        elif problem == "cache":
            cache = ["invalid"]
        else:
            cache[problem] = ["invalid"]
        router.services["kinoko"].db.put_rating_cache("qq", cache)
        row = await admin.account("qq")
        assert row["rating"] is None and row["rating_state"] == "needs_sync"
        json.dumps(row, allow_nan=False)

    asyncio.run(run())


def test_failure_retains_sync_date_rating_binding_and_never_echoes_credentials(system):
    async def run():
        router, admin, client, _ = system
        await router.force_update("qq")
        before = await admin.account("qq")

        def fail(*args, **kwargs):
            raise KinokoAPIError("remote echoed tk_test and tk_new_secret")

        client.hiroba = client.kinoko = client.hiroba_recent = fail
        for data in (
            {"owner_id": "qq", "source": "kinoko", "action": "sync"},
            {
                "owner_id": "qq",
                "source": "kinoko",
                "action": "bind",
                "token": "tk_new_secret",
                "player_id": "other",
                "server": "cn",
            },
        ):
            with pytest.raises(AdminError) as error:
                await admin.perform(data)
            assert "tk_" not in str(error.value)
        assert await admin.account("qq") == before
        assert (await router.services["kinoko"]._binding("qq"))["apikey"] == "tk_test"
        assert "tk_test" not in await router.get_rating_text("qq")

    asyncio.run(run())


def test_completed_sync_without_rating_has_its_own_display_state(system):
    async def run():
        router, admin, _, _ = system
        synced_at = "2026-10-01T00:00:00+00:00"
        router.services["kinoko"].db.put_rating_cache(
            "qq",
            {
                "meta": {"playerId": "001234", "server": "cn"},
                "ratingAlgorithmVersion": RATING_ALGORITHM_VERSION,
                "_cacheSchema": RATING_CACHE_SCHEMA,
                "profileSyncedAt": synced_at,
                "ratingUnavailable": True,
            },
        )
        row = await admin.account("qq")
        assert row["rating_state"] == "no_ratable_scores"
        assert row["last_sync_at"] == synced_at
        assert row["rating"] is None and row["rating_at"] is None

    asyncio.run(run())


def test_syncing_noncurrent_source_does_not_switch_current_and_serializes(system):
    async def run():
        router, admin, _, _ = system
        await router.bind_sakura("qq", "s" * 48)
        started, release = asyncio.Event(), asyncio.Event()

        async def sync(owner):
            assert owner == "qq"
            started.set()
            await release.wait()
            return True, "done"

        router.services["kinoko"].force_update = sync
        sync_task = asyncio.create_task(
            admin.perform({"owner_id": "qq", "source": "kinoko", "action": "sync"})
        )
        await started.wait()
        unbind_task = asyncio.create_task(router.unbind("qq"))
        await asyncio.sleep(0)
        assert not unbind_task.done()
        release.set()
        updated, _ = await asyncio.wait_for(asyncio.gather(sync_task, unbind_task), 3)
        assert updated["message"] == "done"
        assert await router.current_source("qq") == "sakura"
        assert await router.services["kinoko"]._binding("qq")
        assert not await router.services["sakura"]._binding("qq")

    asyncio.run(run())


def test_bot_and_caller_comparison_use_distinct_targets_with_shared_budget(
    system, tmp_path
):
    async def run():
        router, _, _, _ = system
        await router.bind_sakura(BOT_OWNER_ID, "b" * 48)
        star = plugin(router, tmp_path)
        ev = event()
        requests = [{"tool": "search_scores", "args": {"detail": "full"}}]
        caller = json.loads(await star.query_rtlink(ev, requests))
        bot = json.loads(await star.query_rtlink(ev, requests, target="bot"))
        assert (
            caller["subject"]["target"] == "caller"
            and bot["subject"]["name"] == "可可子"
        )
        assert caller["source"] == "菌菌" and bot["source"] == "Sakura"
        assert "900000" in caller["results"][0]["data"]
        assert "1000000" in bot["results"][0]["data"]
        assert ev._rtlink_ai_state["calls"] == 2
        assert "已提供" in await star.query_rtlink(ev, requests, target="bot")
        assert "预算已用完" in await star.get_player_overview(ev, target="bot")
        assert "b" * 48 not in json.dumps(bot)

    asyncio.run(run())


@pytest.mark.parametrize(
    "tool,args",
    [
        ("get_player_overview", []),
        ("query_song_brief", ["1"]),
        ("recommend_practice", []),
        ("evaluate_player_dan", [2025, "十段"]),
    ],
)
def test_shortcuts_support_bot_and_unbound_bot_never_reads_caller(
    system, tmp_path, tool, args
):
    async def run():
        router, _, kinoko, sakura = system
        star = plugin(router, tmp_path)
        result = await getattr(star, tool)(event(), *args, target="bot")
        assert "可可子" in result and "尚未绑定" in result
        assert kinoko.calls == sakura.calls == 0
        await router.bind_sakura(BOT_OWNER_ID, "b" * 48)
        result = await getattr(star, tool)(event(), *args, target="bot")
        assert result.startswith("查询对象：可可子（AI 自己）")
        assert kinoko.calls == 0

    asyncio.run(run())


@pytest.mark.parametrize("target", ["other-qq", "__rtlink_ai__", "", None, [], 123])
def test_llm_cannot_choose_arbitrary_owner(system, tmp_path, target):
    async def run():
        router, _, kinoko, sakura = system
        star = plugin(router, tmp_path)
        ev = event()
        result = json.loads(
            await star.query_rtlink(ev, [{"tool": "get_player_rating"}], target=target)
        )
        assert result["status"] == "invalid_argument"
        assert "仅支持" in await star.get_player_overview(ev, target=target)
        assert not hasattr(ev, "_rtlink_ai_state")
        assert kinoko.calls == sakura.calls == 0

    asyncio.run(run())


def make_web_api(router, config=None):
    request = SimpleNamespace(
        username="admin", headers={}, content_type="application/json", query={}
    )
    request.raw = b"{}"

    async def body():
        return request.raw

    request.body = body
    web = SimpleNamespace(
        request=request,
        json_response=lambda data, **kwargs: (data, 200, kwargs.get("headers")),
        error_response=lambda message, status_code=400: (
            {"message": message},
            status_code,
            {},
        ),
    )
    routes = []
    context = SimpleNamespace(
        registered_web_apis=routes,
        register_web_api=lambda *args: routes.append(args),
        get_config=lambda: {"dashboard": {"username": "admin"}},
    )
    star = object.__new__(main.RTLinkPlugin)
    star.service, star.context = router, context
    star.cfg = {} if config is None else config
    star.sync_runner = main.ScoreSyncRunner(router, main.logger, star._refresh_sync_hint)
    star.auto_sync = None
    star._auto_sync_lock = asyncio.Lock()
    star._terminating = False
    api = AdminAPI(star, web)
    api.register()
    return api, web, routes


def test_dashboard_auth_no_store_and_unload(system):
    async def run():
        router, _, _, _ = system
        api, web, routes = make_web_api(router)
        assert [route[0] for route in routes] == [
            "/rt_link/admin/users",
            "/rt_link/admin/account",
            "/rt_link/admin/action",
            "/rt_link/admin/settings",
            "/rt_link/admin/settings/save",
            "/rt_link/admin/groups",
            "/rt_link/admin/queries",
            "/rt_link/admin/queries/history",
            "/rt_link/admin/queries/change",
            "/rt_link/admin/queries/run",
            "/rt_link/admin/medals",
            "/rt_link/admin/medals/users",
            "/rt_link/admin/medals/change",
            "/rt_link/admin/medals/animation",
            "/rt_link/admin/rating-history",
            "/rt_link/admin/rating-history/users",
            "/rt_link/admin/sync-logs",
            "/rt_link/admin/sync-all",
        ]
        users = routes[0][1]
        assert (await users())[2] == {"Cache-Control": "no-store"}
        groups = routes[5][1]
        assert (await groups())[0]["items"] == []

        async def call(action, **params):
            assert action == "get_group_list"
            return {"data": [
                {"group_id": 12345, "group_name": " 太鼓群 ", "private": "secret"},
                {"group_id": 12345}, {"group_id": "bad"}, None,
            ]}

        adapter = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="qq", name="aiocqhttp"),
            get_client=lambda: SimpleNamespace(call_action=call),
        )
        api.plugin.context.platform_manager = SimpleNamespace(get_insts=lambda: [adapter])
        assert await groups() == ({
            "items": [{"group_id": "12345", "group_name": "太鼓群", "platform_id": "qq"}],
            "multiple": False, "complete": True,
        }, 200, {"Cache-Control": "no-store"})
        web.request.username = None
        assert all([(await route[1]())[1] == 401 for route in routes])
        web.request.username = "api_key:scoped"
        assert all([(await route[1]())[1] == 403 for route in routes])
        web.request.username = "other-user"
        assert all([(await route[1]())[1] == 403 for route in routes])
        web.request.username = "admin"
        web.request.query = {"unexpected": "1"}
        assert (await users())[1] == 400
        web.request.query = {}
        web.request.headers = {"Sec-Fetch-Site": "cross-site"}
        assert all([(await route[1]())[1] == 403 for route in routes])
        web.request.headers = {}
        api.close()
        assert not routes and (await users())[1] == 503

    asyncio.run(run())


def test_dashboard_shows_each_sync_with_rating_delta_and_keeps_rebound_players_separate(system):
    async def run():
        router, _, kinoko, sakura = system
        api, web, routes = make_web_api(router)
        api.plugin.context.get_config = lambda: {"dashboard": {"username": "admin"}}
        handlers = {route: handler for route, handler, _, _ in routes}
        history = handlers["/rt_link/admin/rating-history"]
        players = handlers["/rt_link/admin/rating-history/users"]
        web.request.query = {"owner_id": "qq"}
        web.request.username = "api_key:operator"
        assert (await history())[1] == 403
        assert (await players())[1] == 403
        web.request.username = "admin"
        assert (await history())[0]["items"] == []

        token = "s" * 48
        assert (await router.bind_sakura("qq", token, nickname="太鼓玩家"))[0]
        assert (await router.force_update("qq"))[0]
        first = (await history())[0]["items"]
        assert len(first) == 1 and first[0]["delta"] is None
        calls = sakura.calls
        await router.get_rating_text("qq")
        assert sakura.calls == calls and (await history())[0]["items"] == first

        logger = SimpleNamespace(info=lambda _: None, warning=lambda _: None)
        await router.sync_bound_scores(asyncio.Event(), logger)
        assert (await history())[0]["items"][0]["delta"] == 0
        assert len(router.services["kinoko"].db.get_rating_sync_history("qq", "001234", "cn")["items"]) == 1

        song = sakura.data["data"]["songs"][0]
        notes = song["good_cnt"] + song["ok_cnt"]
        song.update(good_cnt=notes, ok_cnt=0)
        assert (await router.force_update("qq"))[0]
        song.update(good_cnt=notes - notes // 5, ok_cnt=notes // 5)
        assert (await router.force_update("qq"))[0]
        sakura.fail = True
        assert not (await router.force_update("qq"))[0]
        sakura.fail = False
        sakura.data["data"]["songs"].clear()
        assert (await router.force_update("qq"))[0]

        data, status, headers = await history()
        assert status == 200 and headers == {"Cache-Control": "no-store"}
        assert len(data["items"]) == 5
        unrated, down, up, same, baseline = data["items"]
        assert unrated["rating"] is None and unrated["delta"] is None
        assert down["delta"] < 0 < up["delta"]
        assert same["delta"] == 0 and baseline == first[0]
        assert token not in json.dumps(data) and "tk_test" not in json.dumps(data)

        sakura.data["taikoId"] = sakura.data["data"]["profile"]["userid"] = "007777"
        assert (await router.bind_sakura("qq", token))[0]
        rebound = (await history())[0]
        assert rebound["selected"] == {"source": "sakura", "player_id": "007777", "server": "cn"}
        assert rebound["items"] == []
        web.request.query = {"owner_id": "qq", "source": "sakura", "player_id": "001234", "server": "cn"}
        assert (await history())[0]["items"] == data["items"]
        web.request.query["before"] = "9223372036854775808"
        assert (await history())[1] == 400
        web.request.query = {"q": "太鼓"}
        assert (await players())[0]["items"] == [{"owner_id": "qq", "name": "太鼓玩家"}]
        assert kinoko.calls == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "raw,content_type,expected",
    [
        (b"invalid", "application/json", 400),
        (b"[]", "application/json", 400),
        (b"{}", "text/plain", 415),
        (b"x" * 4097, "application/json", 413),
        (b"{}", "application/json", 400),
    ],
)
def test_dashboard_rejects_malformed_requests(system, raw, content_type, expected):
    async def run():
        router, _, kinoko, sakura = system
        _, web, routes = make_web_api(router)
        web.request.raw, web.request.content_type = raw, content_type
        assert (await routes[2][1]())[1] == expected
        assert kinoko.calls == sakura.calls == 0

    asyncio.run(run())


class DashboardConfig(dict):
    saved = None
    fail = False

    def save_config(self):
        if self.fail:
            raise OSError("write failed")
        self.saved = dict(self)


def test_dashboard_query_limit_reads_saves_and_applies_current_config(system):
    async def run():
        router, _, _, _ = system
        key = "ai_query_limit_per_message"
        config = DashboardConfig(sync_ttl=300)
        api, web, routes = make_web_api(router, config)
        read, save = routes[3][1], routes[4][1]
        assert await read() == (
            {
                key: 2,
                "leaderboard_enabled": True,
                "leaderboard_progress_period": "month",
                "leaderboard_schedules": [],
                **AUTO_SYNC_DEFAULTS,
            },
            200,
            {"Cache-Control": "no-store"},
        )

        for invalid in (
            {},
            {key: True},
            {key: -1},
            {key: "4"},
            {key: 4.5},
            {key: 0, "sync_ttl": 0},
        ):
            web.request.raw = json.dumps(invalid).encode()
            assert (await save())[1] == 400
        assert config.saved is None

        web.request.raw = b'{"ai_query_limit_per_message": 0}'
        config.fail = True
        assert (await save())[1] == 500
        assert key not in config
        config.fail = False
        assert (await save())[:2] == ({key: 0}, 200)
        assert config.saved == {"sync_ttl": 300, key: 0}
        assert "预算已用完" in await api.plugin.get_player_overview(event())

        config[key] = 4
        assert (await read())[0][key] == 4

    asyncio.run(run())


def test_dashboard_sync_logs_are_admin_only_and_select_one_run(system):
    async def run():
        router, _, _, _ = system
        api, web, routes = make_web_api(router)
        api.plugin.db = router.services["kinoko"].db
        read = next(handler for path, handler, *_ in routes if path.endswith("/sync-logs"))
        assert (await read())[0] == {
            "runs": [], "selected_id": None, "items": [], "running_since": None, "sync_error": "",
        }
        api.plugin.db.save_auto_sync_run({"failed": 1}, [{"owner_id": BOT_OWNER_ID}])
        api.plugin.db.save_auto_sync_run({"failed": 0}, [])
        api.plugin.sync_runner.current = SyncProgress("scheduled", "2026-12-14T04:00:00+08:00")
        data, code, headers = await read()
        assert code == 200 and headers == {"Cache-Control": "no-store"}
        assert data["running_since"] and data["selected_id"] == 2 and not data["items"]
        assert data["trigger"] == "scheduled"
        web.request.query = {"run_id": "1"}
        assert (await read())[0]["items"][0]["account"] == "可可子"
        for query in ({"run_id": "-1"}, {"run_id": "0"}, {"run_id": "1.2"},
                      {"run_id": "1" * 25}, {"owner_id": "qq"}, {"status_only": "0"},
                      {"run_id": "2", "status_only": "1"}):
            web.request.query = query
            assert (await read())[1] == 400
        web.request.query = {"run_id": "3"}
        assert (await read())[1] == 404
        web.request.username = "api_key:scoped"
        assert (await read())[1] == 403

    asyncio.run(run())


def test_manual_batch_works_with_timer_off_and_deduplicates_requests(system, monkeypatch):
    async def run():
        router, _, kinoko, sakura = system
        first, second = router.services.values()
        binding = await first._binding("qq")
        await first.store.save({"qq": binding, "other": binding})
        await second.store.save({BOT_OWNER_ID: binding})
        config = {
            "auto_sync_enabled": False, "auto_sync_time": "invalid",
            "auto_sync_interval_seconds": 13, "auto_sync_max_retries": 0,
        }
        before = config.copy()
        api, web, routes = make_web_api(router, config)
        api.plugin.db = first.db
        handlers = {path: handler for path, handler, *_ in routes}
        start = handlers["/rt_link/admin/sync-all"]
        read = handlers["/rt_link/admin/sync-logs"]
        assert next(route[2] for route in routes if route[1] == start) == ["POST"]
        paused, release = asyncio.Event(), asyncio.Event()
        waits = []

        async def wait(stop, seconds):
            if seconds:
                waits.append(seconds)
                paused.set()
                await release.wait()
            return stop.is_set()

        monkeypatch.setattr(source_service, "_wait_for_stop", wait)
        web.request.raw = b'{"owner_id":"qq"}'
        assert (await start())[1] == 400
        web.request.raw = b"{}"
        web.request.username = "api_key:scoped"
        assert (await start())[1] == 403
        web.request.username = "admin"
        config["auto_sync_max_retries"] = -1
        assert (await start())[1] == 400
        config["auto_sync_max_retries"] = 0
        runner = api.plugin.sync_runner
        assert runner.current is None
        try:
            responses = await asyncio.wait_for(asyncio.gather(start(), start()), timeout=3)
            assert sorted(data["started"] for data, _, _ in responses) == [False, True]
            assert all(code == 200 and h["Cache-Control"] == "no-store" for _, code, h in responses)
            await asyncio.wait_for(paused.wait(), timeout=5)
            web.request.query = {"status_only": "1"}
            status = (await read())[0]
            assert status["trigger"] == "manual" and status["running_since"]
            assert status["total"] == 3 and 1 <= status["processed"] <= 2
            assert "items" not in status and "tk_test" not in str(status)
            web.request.query = {}
            assert not (await start())[0]["started"]
            assert (await read())[0]["runs"] == []
        finally:
            release.set()
            await asyncio.wait_for(runner._task, timeout=5)
        data = (await read())[0]
        assert not data["running_since"] and not data["sync_error"]
        assert len(data["runs"]) == 1 and data["runs"][0]["trigger"] == "manual"
        assert data["runs"][0]["success"] == 3 and data["runs"][0]["max_retries"] == 0
        assert waits == [13] and kinoko.calls == 4 and sakura.calls == 1
        assert api.plugin.auto_sync is None and config == before
        api.plugin._terminating = True
        assert (await start())[1] == 503

    asyncio.run(run())


def test_dashboard_auto_sync_saves_and_replaces_running_schedule(system):
    async def run():
        router, _, _, _ = system
        config = DashboardConfig(ai_query_limit_per_message=4)
        api, web, routes = make_web_api(router, config)
        read, save = routes[3][1], routes[4][1]
        star = api.plugin
        weekly = {
            **AUTO_SYNC_DEFAULTS,
            "auto_sync_enabled": True,
            "auto_sync_frequency": "weekly",
            "auto_sync_weekday": "周五",
            "auto_sync_time": "03:42",
            "auto_sync_interval_seconds": 15,
            "auto_sync_max_retries": 0,
        }

        async def post(data):
            web.request.raw = json.dumps(data).encode()
            return await save()

        for invalid in (
            {"auto_sync_enabled": 1},
            {"auto_sync_time": "24:00"},
            {"auto_sync_weekday": "周八"},
            {"auto_sync_month_day": 32},
            {"auto_sync_interval_seconds": 0},
            {"auto_sync_interval_seconds": 301},
            {"auto_sync_max_retries": True},
            {"auto_sync_max_retries": -1},
            {"auto_sync_max_retries": 11},
            {"sync_ttl": 30},
        ):
            assert (await post(weekly | invalid))[1] == 400
        assert config.saved is None and star.auto_sync is None

        try:
            assert (await post(weekly))[:2] == (weekly, 200)
            first = star.auto_sync
            assert first.schedule.weekday == 4
            assert first.schedule.interval_seconds == 15
            assert first.schedule.max_retries == 0
            assert first.schedule.at.isoformat(timespec="minutes") == "03:42"
            assert config.saved == {"ai_query_limit_per_message": 4, **weekly}
            assert (await post(weekly))[1] == 200 and star.auto_sync is first
            legacy = {k: v for k, v in weekly.items() if k != "auto_sync_max_retries"}
            assert (await post(legacy))[1] == 200 and star.auto_sync is first
            legacy.pop("auto_sync_interval_seconds")
            assert (await post(legacy))[1] == 200 and star.auto_sync is first
            assert config["auto_sync_interval_seconds"] == 15 and config["auto_sync_max_retries"] == 0

            monthly = weekly | {
                "auto_sync_frequency": "monthly",
                "auto_sync_month_day": 31,
                "auto_sync_max_retries": 10,
            }
            config.fail = True
            assert (await post(monthly))[1] == 500
            assert config["auto_sync_frequency"] == "weekly"
            assert star.auto_sync is first and not first._stop.is_set()
            config.fail = False
            assert (await post(monthly))[:2] == (monthly, 200)
            assert first._task.done()
            second = star.auto_sync
            assert second.schedule.month_day == 31
            assert second.schedule.max_retries == 10

            disabled = monthly | {"auto_sync_enabled": False}
            assert (await post(disabled))[:2] == (disabled, 200)
            assert second._task.done() and star.auto_sync is None
            assert (await read())[0] == {
                "ai_query_limit_per_message": 4,
                "leaderboard_enabled": True,
                "leaderboard_progress_period": "month",
                "leaderboard_schedules": [],
                **disabled,
            }
        finally:
            if star.auto_sync is not None:
                await star.auto_sync.close()

    asyncio.run(run())


def test_dashboard_leaderboard_switch_pauses_and_resumes_saved_plans(system, tmp_path):
    async def run():
        router, _, _, _ = system
        plan = {
            "__template_key": "progress",
            "enabled": True,
            "target": "qq:GroupMessage:123456789",
        }
        config = DashboardConfig(leaderboard_schedules=[plan])
        api, web, routes = make_web_api(router, config)
        read, save = routes[3][1], routes[4][1]
        publisher = LeaderboardPublisher(
            api.plugin.context, router.services["kinoko"], tmp_path, mock.logger
        )
        api.plugin.leaderboards = publisher
        key = "leaderboard_enabled"

        async def post(value):
            web.request.raw = json.dumps({key: value}).encode()
            return await save()

        try:
            await publisher.apply_config(config)
            original = publisher._task
            assert original is not None and (await read())[0][key] is True
            assert (await post(0))[1] == 400

            config.fail = True
            assert (await post(False))[1] == 500
            assert publisher._task is original and key not in config
            config.fail = False

            assert (await post(False))[:2] == ({key: False}, 200)
            assert original.done() and publisher._task is None
            assert config.saved == {"leaderboard_schedules": [plan], key: False}
            assert (await read())[0][key] is False
            await publisher.apply_config(config)
            assert publisher._task is None

            assert (await post(True))[:2] == ({key: True}, 200)
            resumed = publisher._task
            assert resumed is not None and resumed is not original
            assert (await post(True))[1] == 200 and publisher._task is resumed
            assert config.saved == {"leaderboard_schedules": [plan], key: True}
        finally:
            await publisher.close()
        await publisher.apply_config(config)
        assert publisher._task is None

    asyncio.run(run())


def test_dashboard_leaderboard_plan_updates_refresh_running_schedule(system, tmp_path):
    async def run():
        router, _, _, _ = system
        target = "qq:GroupMessage:123456789"
        plan = {"target": target, "enabled": True, "__template_key": "progress"}
        key = "leaderboard_schedules"
        config = DashboardConfig(leaderboard_schedules=[plan])
        api, web, routes = make_web_api(router, config)
        read, save = routes[3][1], routes[4][1]
        publisher = LeaderboardPublisher(
            api.plugin.context, router.services["kinoko"], tmp_path, mock.logger
        )
        api.plugin.leaderboards = publisher

        async def post(plans, enabled=True):
            web.request.raw = json.dumps({key: plans, "leaderboard_enabled": enabled}).encode()
            return await save()

        try:
            await publisher.apply_config(config)
            first = publisher._task
            defaults = LEADERBOARD_PLAN_DEFAULTS | plan
            assert (await read())[0][key] == [defaults]
            assert (await post([plan]))[1] == 200
            assert publisher._task is first
            for invalid in (
                "plans",
                [plan | {"target": "0"}],
                [plan | {"target": "123abc"}],
                [plan | {"target": "123 0"}],
                [plan | {"target": f"{target} other:GroupMessage:123456789"}],
                [plan | {"target": "", "enabled": True}],
                [plan | {"target": 123456789}],
                [plan | {"period": "year"}],
                [plan | {"period": 30}],
                [plan | {"period_mode": "next"}],
                [plan | {"period_mode": True}],
                [plan | {"time": "24:00"}],
                [plan | {"frequency": "monthly", "month_day": 0}],
            ):
                assert (await post(invalid))[1] == 400
                assert publisher._task is first and config[key] == [defaults]

            changed = plan | {
                "target": f" {target} ",
                "frequency": "monthly",
                "month_day": 31,
                "time": " 21:15 ",
                "period": "week",
                "period_mode": "previous",
            }
            draft = {"enabled": False, "frequency": "daily"}
            config.fail = True
            assert (await post([changed, draft]))[1] == 500
            assert publisher._task is first and config[key] == [defaults]
            config.fail = False
            response, status, _ = await post([changed, draft])
            assert status == 200 and first.done()
            second = publisher._task
            (active,) = publisher._schedules
            assert active.origin == target and active.period == "week"
            assert active.period_mode == "previous"
            assert active.clock.month_day == 31 and active.clock.at.strftime("%H:%M") == "21:15"
            assert response[key] == [
                defaults | changed | {"target": target, "time": "21:15"},
                LEADERBOARD_PLAN_DEFAULTS | draft,
            ]
            assert (await read())[0][key] == config.saved[key] == response[key]

            current = changed | {"period_mode": "current"}
            assert (await post([current, draft]))[1] == 200
            assert second.done() and next(iter(publisher._schedules)).period_mode == "current"
            second = publisher._task

            assert (await post([changed], enabled=False))[1] == 200
            assert second.done() and publisher._task is None
            assert config.saved[key] == response[key][:1]
            assert (await post([plan | {"target": " 123456789 "}]))[1] == 200
            assert config.saved[key][0]["target"] == "123456789"
            multi = plan | {"target": f"  {target}  777  888 777 ", "period": "day"}
            assert (await post([multi]))[1] == 200
            assert (await read())[0][key][0]["target"] == f"{target} 777 888"
            assert [(s.origin, s.period) for s in publisher._schedules] == [
                (target, "day"), ("777", "day"), ("888", "day")
            ]
            assert (await post([plan]))[1] == 200
            assert [s.origin for s in publisher._schedules] == [target]
            assert (await post([]))[1] == 200
            assert config.saved[key] == [] and publisher._task is None
            data = {key: [], "leaderboard_enabled": False}
            for period in (None, 30, True, [], "year", "7"):
                web.request.raw = json.dumps(data | {"leaderboard_progress_period": period}).encode()
                assert (await save())[1] == 400
                assert "leaderboard_progress_period" not in config
            for period in ("day", "week", "month"):
                data["leaderboard_progress_period"] = period
                web.request.raw = json.dumps(data).encode()
                assert (await save())[:2] == (data, 200)
                assert (await read())[0]["leaderboard_progress_period"] == period
        finally:
            await publisher.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "changes",
    [
        {"owner_id": "unknown"},
        {"source": "unknown"},
        {"action": "delete_all"},
        {"token": "bad"},
        {"server": "bad"},
        {"player_id": "../bad"},
    ],
)
def test_invalid_management_does_not_touch_bindings(system, changes):
    async def run():
        router, admin, client, _ = system
        before = copy.deepcopy(await router.services["kinoko"].store.load())
        data = {
            "owner_id": "qq",
            "source": "kinoko",
            "action": "bind",
            "token": "tk_new",
            "player_id": "001234",
            "server": "cn",
            **changes,
        }
        with pytest.raises(AdminError):
            await admin.perform(data)
        assert before == await router.services["kinoko"].store.load()
        assert client.calls == 0

    asyncio.run(run())


def test_plugin_wires_persistent_stores_and_routes_and_cleans_up(tmp_path, monkeypatch):
    async def run():
        monkeypatch.setattr(main.StarTools, "get_data_dir", lambda _: tmp_path)
        context = mock.Context({"chart_library_auto_install": False})
        context.registered_web_apis = []
        context.register_web_api = lambda *args: context.registered_web_apis.append(
            args
        )
        _, web, _ = make_web_api(None)
        monkeypatch.setattr(sys.modules["astrbot.api"], "web", web, raising=False)
        star = main.RTLinkPlugin(context)
        assert star.admin_api is not None
        await star.service.known_store.save({"user": {"kinoko": {"player_id": "123"}}})
        assert "known_accounts" in star._kv
        assert len(context.registered_web_apis) == 18
        await star.terminate()
        assert not context.registered_web_apis

    asyncio.run(run())
