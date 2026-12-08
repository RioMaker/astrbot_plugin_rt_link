"""Offline acceptance tests for ordered charts and the registered query surface."""

import asyncio
import json
import sqlite3
import sys
from dataclasses import dataclass
from types import SimpleNamespace

import mock_astrbot as mock
import pytest

mock.install()

import main
from account_admin import AdminAPI
from chart_library import ChartLibrary
from configuration_index import INDEX_VERSION
from query_drafts import TOOL_NAME, DraftGenerator
from query_gateway import run_configuration_actions
from registered_queries import (
    QueryError,
    QueryExecutor,
    QueryRegistry,
    render_group_result,
)
from scripts import build_chart_library as builder
from scripts.rebuild_configuration_index import rebuild
from scripts.tja_timeline import parse_timelines

COLLISION_A = "1111111112121211"
COLLISION_B = "1111111121212111"
CROSSING = "0000000000001212,\n2121" + "0" * 12 + ","


def make_library(tmp_path, patch):
    ese = tmp_path / "ese"
    ese.mkdir()
    cases = [
        ("a", "Collision A", 120, "Oni", COLLISION_A + ","),
        ("b", "Collision B", 120, "Oni", COLLISION_B + ","),
        ("cross", "跨小节", 120, "Oni", CROSSING),
        ("fast", "高速", 240, "Oni", CROSSING),
        ("same", "跨小节", 120, "Oni", "11111111,"),
        ("ura", "跨小节", 120, "Edit", CROSSING),
        (
            "branch",
            "分歧",
            120,
            "Oni",
            "#BRANCHSTART p,50,90\n#M\n" + CROSSING + "\n#BRANCHEND",
        ),
        (
            "distinct",
            "三路线",
            120,
            "Oni",
            "#BRANCHSTART p,50,90\n#N\n1111,\n#E\n2222,\n#M\n1212,\n#BRANCHEND",
        ),
        ("example", "天竺2000", 180, "Oni", "11121211" + "0" * 8 + ","),
    ]
    chart_rows = []
    for stem, name, bpm, course, body in cases:
        path = ese / f"{stem}.tja"
        path.write_text(
            f"TITLE:{name}\nBPM:{bpm}\nCOURSE:{course}\nLEVEL:9\n#START\n{body}\n#END\n",
            encoding="utf-8",
        )
        routes = parse_timelines(path)[0]["routes"]
        reference = routes.get("M", routes.get("single"))
        chart_rows.append(
            {
                "relativePath": path.name,
                "course": course.lower(),
                "fingerprint": stem,
                "title": name,
                "level": 9,
                "totalNotes": len(reference["taps"]),
                "features": {},
                "rhythmProfile": {},
                "warnings": [],
            }
        )
    patch.setattr(
        builder.subprocess,
        "check_output",
        lambda args, **kw: "fixture-revision" if "rev-parse" in args else "",
    )
    patch.setattr(
        builder, "load_charts", lambda _: {(1, 4): {"title": "跨小节", "totalNotes": 8}}
    )
    patch.setattr(builder, "load_aliases", lambda *args: {"songs": {}})
    index, mapping = tmp_path / "index.json", tmp_path / "mapping.json"
    index.write_text(
        json.dumps(
            {
                "eseRevision": "fixture-revision",
                "parserId": "v5",
                "charts": chart_rows,
            }
        )
    )
    mapping.write_text(
        json.dumps(
            {
                "eseRevision": "fixture-revision",
                "mappings": [
                    {
                        "songNo": 1,
                        "level": 4,
                        "status": "matched",
                        "selected": {
                            "relativePath": "cross.tja",
                            "course": "oni",
                            "fingerprint": "cross",
                        },
                    }
                ],
            }
        )
    )
    root = tmp_path / "library"
    builder.build(ese, index, mapping, root)
    return ChartLibrary(root)


@pytest.fixture
def library(tmp_path, monkeypatch):
    return make_library(tmp_path, monkeypatch)


def search(library, action, **args):
    (result,) = run_configuration_actions(library, [(action, args)])
    return result


def test_cross_measure_ordered_color_speed_and_fallback(library):
    args = {"pattern": "12122121", "bpm": 120, "limit": 8}
    result = search(library, "find_configuration", **args)
    assert result["status"] == "ok"
    assert {row["variant"] for row in result["items"]} == {
        "cross.tja",
        "ura.tja",
        "branch.tja",
    }
    cross = next(row for row in result["items"] if row["variant"] == "cross.tja")
    assert cross["startMeasure"] == 1 and cross["endMeasure"] == 2
    assert cross["taps"][4]["measure"] == 2 and cross["taps"][4]["position"] == "0"
    assert cross["pattern"] == "dkdkkdkd"
    assert cross["gapSeconds"] == pytest.approx([0.125] * 7)
    assert cross["hitsPerSecond"] == 8 and cross["mapping"] == "verified"
    assert [
        row["route"] for row in result["items"] if row["variant"] == "branch.tja"
    ] == ["M"]
    assert result["timeOrigin"] == "#START"
    similar = search(library, "similar_configuration", **args)
    fast = next(row for row in similar["items"] if row["variant"] == "fast.tja")
    assert fast["pattern"] == cross["pattern"] and fast["gaps"] == cross["gaps"]
    assert fast["hitsPerSecond"] == 16 and fast["speedDistance"] == pytest.approx(1)
    assert fast["distance"] > cross["distance"]
    fallback = search(library, "near_difficulty", song_name="分歧", route="N")[
        "reference"
    ]
    assert fallback["route"] == "N" and fallback["fallbackDuplicateOf"] == "M"


def test_same_aggregate_is_not_same_configuration(library):
    first = library.query("Collision A")["summary"]
    second = library.query("Collision B")["summary"]
    for field in ("notes", "colorSwitches", "topTriplets", "minGapSeconds"):
        assert first[field] == second[field]
    for pattern, variant in ((COLLISION_A, "a.tja"), (COLLISION_B, "b.tja")):
        result = search(library, "find_configuration", pattern=pattern, bpm=120)
        assert [row["variant"] for row in result["items"]] == [variant]
        assert [t["timeSeconds"] for t in result["items"][0]["taps"]] == pytest.approx(
            [i / 8 for i in range(16)]
        )


def test_chart_version_difficulty_and_title_disambiguation(library):
    ambiguous = search(library, "near_difficulty", song_name="跨小节", level="鬼")
    assert ambiguous["status"] == "ambiguous"
    assert {row["variant"] for row in ambiguous["candidates"]} == {
        "cross.tja",
        "same.tja",
    }
    chart = next(
        row for row in ambiguous["candidates"] if row["variant"] == "cross.tja"
    )
    with pytest.raises(ValueError, match="buildId"):
        search(library, "near_difficulty", song_name=chart["chartKey"])
    stale = search(
        library, "near_difficulty", song_name=chart["chartKey"], build_id="prior"
    )
    assert stale["status"] == "stale_build"
    neighbors = search(
        library,
        "near_difficulty",
        song_name=chart["chartKey"],
        build_id=ambiguous["buildId"],
    )
    assert neighbors["reference"]["variant"] == "cross.tja"
    assert neighbors["reference"]["route"] == "single"
    assert [row["distance"] for row in neighbors["items"]] == sorted(
        row["distance"] for row in neighbors["items"]
    )
    assert all(row["chartKey"] != chart["chartKey"] for row in neighbors["items"])
    ura = search(library, "near_difficulty", song_name="跨小节", level="里")
    assert (
        ura["reference"]["variant"] == "ura.tja"
        and ura["reference"]["mapping"] == "ESE-only"
    )


def test_rebuild_uses_verified_archive_and_changes_build(library):
    library._refresh()
    old = library._build_id
    directory = library.root / "versions" / old
    with sqlite3.connect(directory / "analysis.sqlite3") as db:
        db.execute("DROP TABLE configuration_routes")
    from chart_library import _file_sha256

    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    del manifest["configurationIndexVersion"]
    db_file = directory / "analysis.sqlite3"
    manifest["files"][db_file.name] = {
        "sha256": _file_sha256(db_file),
        "bytes": db_file.stat().st_size,
    }
    manifest_path.write_text(json.dumps(manifest))
    library.invalidate()
    assert (
        search(library, "find_configuration", pattern=COLLISION_A)["status"]
        == "index_required"
    )
    new = rebuild(library.root)
    assert new != old and rebuild(library.root) == new
    assert library.status()["configurationIndexVersion"] == INDEX_VERSION
    assert search(library, "find_configuration", pattern=COLLISION_A)["buildId"] == new
    assert directory.exists()


@dataclass
class Tool:
    name: str
    description: str = ""
    parameters: dict | None = None
    handler: object = None
    handler_module_path: str | None = "data.plugins.rt_link"
    active: bool = True


class Tools:
    def __init__(self, plugin, *, available=True):
        self.tools = (
            [Tool(main.REGISTERED_QUERY_TOOL, handler=plugin.query_rtlink_registered)]
            if available
            else []
        )

    def get_tool(self, name):
        return next((tool for tool in self.tools if tool.name == name), None)

    def remove_tool(self, name):
        self.tools = [tool for tool in self.tools if tool.name != name]

    def add_tool(self, tool):
        self.remove_tool(tool.name)
        self.tools.append(tool)


class Context(mock.Context):
    def __init__(self):
        super().__init__({"dashboard": {"username": "admin"}})
        self.registered_web_apis = []
        self.model_calls = []
        self.selected_provider = "main"

    def register_web_api(self, *route):
        self.registered_web_apis.append(route)

    async def get_current_chat_provider_id(self, origin):
        return self.selected_provider

    async def llm_generate(self, **args):
        self.model_calls.append(args)
        return SimpleNamespace(
            completion_text=json.dumps(
                {
                    "id": "ura_near",
                    "name": "里谱参考曲",
                    "description": "只列出里谱的近似难度曲。",
                    "steps": [
                        {
                            "action": "near_difficulty",
                            "inputs": ["song_name", "level"],
                            "fixed": {"match_level": 5},
                        }
                    ],
                    "example": {"song_name": "天竺2000", "level": "鬼"},
                }
            )
        )


def make_plugin(tmp_path, library):
    star = object.__new__(main.RTLinkPlugin)
    star.service = None  # Any account access, networking, or sync fails the test.
    star.context = Context()
    star.cfg = {}
    star.query_registry = QueryRegistry(tmp_path / "queries.sqlite3")
    star.query_executor = QueryExecutor(star.query_registry, library)
    star.query_drafts = DraftGenerator(star.query_registry, star.context, star.cfg)
    return star


def fake_event(*, private=False):
    event = mock.AstrMessageEvent(
        "qq", private, False, "查询配置", group_id="" if private else "123"
    )
    event.unified_msg_origin = "qq:GroupMessage:123"
    event.sends = []

    async def send(value):
        event.sends.append(value)

    event.send = send
    return event


def test_leaderboard_is_group_only_and_independent_of_registered_queries(monkeypatch):
    async def run():
        plugin = object.__new__(main.RTLinkPlugin)
        plugin.cfg = {"registered_query_limit_per_message": 0, "leaderboard_progress_period": "week"}
        calls = []

        async def preview(config, platform, group, period, date):
            calls.append((platform, group, period, date))
            await asyncio.sleep(0)
            return [b"page1", b"page2"]

        plugin.leaderboards = SimpleNamespace(preview=preview)
        monkeypatch.setitem(sys.modules, "astrbot.api.message_components",
                            SimpleNamespace(Image=SimpleNamespace(fromBytes=bytes)))
        shared = Tools(plugin, available=False)
        board = Tool(main.LEADERBOARD_TOOL, handler=plugin.show_rtlink_leaderboard)
        shared.add_tool(board)

        async def prepare(event):
            event.chain_result = list
            req = SimpleNamespace(func_tool=shared)
            await plugin.registered_query_catalog(event, req)
            assert shared.get_tool(board.name) is board
            return req.func_tool.get_tool(board.name)

        for reason in ("private", "no_group", "platform", "plugin", "disabled", "inactive"):
            ev = fake_event()
            if reason == "private":
                ev._private = True
            elif reason == "no_group":
                ev._group_id = ""
            elif reason == "platform":
                ev.get_platform_name = lambda: "other"
            elif reason == "plugin":
                ev.plugins_name = ["other"]
            plugin.cfg["ai_query_limit_per_message"] = 0 if reason == "disabled" else 2
            board.active = reason != "inactive"
            assert await prepare(ev) is None
            assert (await board.handler(ev)).stopped
            assert not ev.sends and not calls

        board.active = True
        ev = fake_event()
        assert await prepare(ev) is board
        wrong = await plugin.query_rtlink(ev, [{"tool": board.name}], export=True)
        assert json.loads(wrong)["status"] == "invalid_argument"
        assert not ev.sends and not hasattr(ev, "_rtlink_ai_state")
        results = await asyncio.gather(board.handler(ev), board.handler(ev, " WEEK "))
        assert all(result.stopped and not result.chain for result in results)
        assert calls == [("qq-adapter", "123", "week", "")]
        assert ev.sends == [[b"page1", b"page2"]]
        await board.handler(ev, "month", "２０２６-１１")
        assert calls[-1] == ("qq-adapter", "123", "month", "2026-11")
        assert ev._rtlink_ai_state["calls"] == 2
        await board.handler(ev, "day")
        assert len(calls) == len(ev.sends) == 2
        assert "预算" in ev.get_extra("rtlink_leaderboard_status")

        ev = fake_event()
        await prepare(ev)
        await board.handler(ev, "year")
        await board.handler(ev, "day", {"group": "999"})
        assert len(calls) == len(ev.sends) == 2 and all("请选择" in msg for msg in ev.sends)
        ev = fake_event()
        await prepare(ev)
        attempts = []

        async def fail_send(message):
            attempts.append(message)
            raise OSError("private transport details")

        ev.send = fail_send
        assert (await board.handler(ev, "day")).stopped
        assert ev.get_extra("rtlink_leaderboard_status") == "进步榜发送失败。"
        await board.handler(ev, "day")
        assert len(attempts) == 1 and len(calls) == 3

        ev = fake_event()
        await prepare(ev)
        plugin.cfg["ai_query_limit_per_message"] = 0
        await board.handler(ev, "day")
        assert not ev.sends and len(calls) == 3

    asyncio.run(run())


def test_group_and_dashboard_executor_order_and_acl(library, tmp_path):
    async def run():
        plugin = make_plugin(tmp_path, library)
        body = {"id": "find_configuration", "args": {"pattern": "12122121", "bpm": 120}}
        web = await plugin.query_executor.run(body)
        assert len(web["results"][0]["items"]) == 3 and not plugin.context.model_calls
        group = fake_event()
        req = SimpleNamespace(func_tool=Tools(plugin))
        await plugin.registered_query_catalog(group, req)
        assert req.func_tool.get_tool(main.REGISTERED_QUERY_TOOL) is not None
        assert req.func_tool.get_tool(TOOL_NAME) is None
        status = await req.func_tool.get_tool(main.REGISTERED_QUERY_TOOL).handler(
            group, body["id"], body["args"]
        )
        assert status.stopped and status.chain == []
        assert group.sends == [render_group_result(web)]
        assert (
            await plugin.query_rtlink_registered(group, body["id"], body["args"])
        ).stopped
        assert "次数" in group.get_extra("rtlink_registered_status")
        assert len(group.sends) == 1
        for blocked in (fake_event(private=True), fake_event()):
            if not blocked.is_private_chat():
                blocked.plugins_name = ["another_plugin"]
            request = SimpleNamespace(func_tool=Tools(plugin))
            await plugin.registered_query_catalog(blocked, request)
            assert request.func_tool.get_tool(main.REGISTERED_QUERY_TOOL) is None
            assert (
                await plugin.query_rtlink_registered(blocked, body["id"], body["args"])
            ).stopped
            assert "无权" in blocked.get_extra("rtlink_registered_status")
        plugin.query_registry.change(
            {"operation": "disable", "id": body["id"], "version": 1}, "admin"
        )
        later = fake_event()
        req = SimpleNamespace(func_tool=Tools(plugin))
        await plugin.registered_query_catalog(later, req)
        assert (
            body["id"]
            not in req.func_tool.get_tool(main.REGISTERED_QUERY_TOOL).description
        )
        assert (
            await plugin.query_rtlink_registered(later, body["id"], body["args"])
        ).stopped
        assert "未启用" in later.get_extra("rtlink_registered_status")
        assert not later.sends
        assert (await plugin.query_executor.run(body))["state"] == "disabled"
        assert not plugin.context.model_calls
        with pytest.raises(QueryError, match="越权"):
            await plugin.query_executor.run(
                {**body, "args": {**body["args"], "owner_id": "123"}}
            )

    asyncio.run(run())


def test_mock_draft_opt_in_permissions_lifecycle_and_origin(library, tmp_path):
    async def run():
        plugin = make_plugin(tmp_path, library)
        disabled = fake_event()
        assert (
            await plugin.draft_rtlink_query(
                disabled, "preset", ["near_difficulty"], {"match_level": 5}
            )
        ).stopped
        assert "未开启" in disabled.get_extra("rtlink_registered_status")
        assert not plugin.context.model_calls
        plugin.cfg.update(
            registered_query_drafts_enabled=True,
            registered_query_draft_provider="separate",
        )
        ordinary_empty = fake_event()
        await plugin.registered_query_catalog(
            ordinary_empty, SimpleNamespace(func_tool=Tools(plugin))
        )
        await plugin.draft_rtlink_query(
            ordinary_empty, "no_results", ["near_difficulty"], {}
        )
        assert not plugin.context.model_calls
        group = fake_event()
        req = SimpleNamespace(func_tool=Tools(plugin, available=False))
        await plugin.registered_query_catalog(group, req)
        assert req.func_tool.get_tool(TOOL_NAME) is None
        req.func_tool = Tools(plugin)
        await plugin.registered_query_catalog(group, req)
        status = await req.func_tool.get_tool(TOOL_NAME).handler(
            group, "preset", ["near_difficulty"], {"match_level": 5}
        )
        assert status.stopped and not status.chain and not group.sends
        assert len(plugin.context.model_calls) == 1
        assert plugin.context.model_calls[0]["chat_provider_id"] == "separate"
        assert (
            "tools" not in plugin.context.model_calls[0]
            and "qq" not in plugin.context.model_calls[0]["prompt"]
        )
        registered = plugin.query_registry.get("ura_near")
        assert registered["state"] == "draft" and registered["origin"]["kind"] == "ai"
        assert registered["origin"]["provider"] == "separate"
        with pytest.raises(QueryError, match="未启用"):
            await plugin.query_executor.run(
                {"id": "ura_near", "args": registered["definition"]["example"]},
                group=True,
            )
        later = fake_event()
        await plugin.registered_query_catalog(
            later, SimpleNamespace(func_tool=Tools(plugin))
        )
        assert (
            await plugin.draft_rtlink_query(
                later, "preset", ["near_difficulty"], {"match_level": 5}
            )
        ).stopped
        assert "已有草稿" in later.get_extra("rtlink_registered_status")
        assert len(plugin.context.model_calls) == 1
        update = plugin.query_registry.change(
            {
                "operation": "update",
                "version": 1,
                "definition": {
                    **registered["definition"],
                    "name": "人工修订",
                },
            },
            "admin",
        )
        assert (
            update["origin"] == registered["origin"]
            and update["revision"]["kind"] == "human"
        )
        delete = plugin.query_registry.change(
            {"operation": "delete", "id": "ura_near", "version": 2}, "admin"
        )
        assert delete["state"] == "deleted"
        restore = plugin.query_registry.change(
            {"operation": "restore", "id": "ura_near", "version": 3}, "admin"
        )
        assert restore["state"] == "disabled"
        assert [
            row["version"] for row in plugin.query_registry.history("ura_near")
        ] == [4, 3, 2, 1]

    asyncio.run(run())


def test_dashboard_request_auth_and_rejects_account_and_arbitrary_actions(
    library, tmp_path
):
    async def run():
        plugin = make_plugin(tmp_path, library)
        request = SimpleNamespace(username=None, headers={}, query={})
        web = SimpleNamespace(
            request=request,
            json_response=lambda data, **kwargs: (200, data),
            error_response=lambda message, status_code: (status_code, message),
        )
        api = AdminAPI(plugin, web)
        api.register()
        handlers = {
            path: handler for path, handler, _, _ in plugin.context.registered_web_apis
        }
        for path in ("", "/run", "/change", "/history"):
            handler = handlers["/rt_link/admin/queries" + path]
            for username, expected in (
                (None, 401),
                ("someone", 403),
                ("api_key:token", 403),
            ):
                request.username = username
                assert (await handler())[0] == expected
        request.username = "admin"
        assert (await handlers["/rt_link/admin/queries"]())[0] == 200
        request.headers["Sec-Fetch-Site"] = "cross-site"
        assert (await handlers["/rt_link/admin/queries"]())[0] == 403
        request.headers.clear()
        request.content_type = "application/json"

        async def body():
            return json.dumps(
                {
                    "id": "find_configuration",
                    "args": {"pattern": "1112", "target": "bot"},
                }
            ).encode()

        request.body = body
        assert (await handlers["/rt_link/admin/queries/run"]())[0] == 400
        with pytest.raises(QueryError, match="白名单"):
            plugin.query_registry.change(
                {
                    "operation": "create",
                    "definition": {
                        "id": "all_accounts",
                        "name": "测试",
                        "description": "测试",
                        "steps": [
                            {"action": "search_scores", "inputs": [], "fixed": {}}
                        ],
                        "example": {},
                    },
                },
                "admin",
            )
        assert not plugin.context.model_calls

    asyncio.run(run())


def test_declarative_composition_uses_one_build(library, tmp_path):
    async def run():
        plugin = make_plugin(tmp_path, library)
        definition = {
            "id": "configuration_and_neighbors",
            "name": "配置与难度参考",
            "description": "组合配置检索与近似难度参考。",
            "steps": [
                {
                    "action": "find_configuration",
                    "inputs": ["pattern", "bpm"],
                    "fixed": {"limit": 1},
                },
                {
                    "action": "near_difficulty",
                    "inputs": ["song_name", "level"],
                    "fixed": {"limit": 3},
                },
            ],
            "example": {
                "pattern": "12122121",
                "bpm": 120,
                "song_name": "天竺2000",
                "level": "鬼",
            },
        }
        saved = plugin.query_registry.change(
            {"operation": "create", "definition": definition}, "admin"
        )
        result = await plugin.query_executor.run(
            {"id": definition["id"], "args": definition["example"]}
        )
        assert saved["state"] == "draft" and result["state"] == "draft"
        exact, nearby = result["results"]
        assert [exact["action"], nearby["action"]] == [
            "find_configuration",
            "near_difficulty",
        ]
        assert exact["buildId"] == nearby["buildId"]
        assert len(exact["items"]) == 1 and len(nearby["items"]) == 3
        assert not plugin.context.model_calls

    asyncio.run(run())


def test_reference_edges_and_region_scope(library):
    base = {"song_name": "1", "level": "鬼", "notes": 4}
    for measure, tap, pattern, position in [(1, 1, "dkdk", "3"), (2, 1, "kdkd", "0")]:
        res = search(
            library, "find_configuration", **base, start_measure=measure, start_tap=tap
        )
        ref = res["reference"]
        assert (ref["pattern"], ref["taps"][0]["position"]) == (pattern, position)
        assert ref["startMeasure"] == ref["endMeasure"] == measure
    for measure, tap in [(1, 5), (2, 2), (3, 1)]:
        assert (
            search(
                library,
                "find_configuration",
                **base,
                start_measure=measure,
                start_tap=tap,
            )["status"]
            == "invalid_argument"
        )
    for route, pattern in [("N", "dddd"), ("E", "kkkk"), ("M", "dkdk")]:
        res = search(
            library,
            "find_configuration",
            song_name="三路线",
            route=route,
            start_measure=1,
            notes=4,
        )
        assert (res["reference"]["route"], res["reference"]["pattern"]) == (
            route,
            pattern,
        )
    for region in ("CN", "JP"):
        with pytest.raises(ValueError, match="白名单"):
            search(library, "near_difficulty", song_name="跨小节", region=region)
    assert (
        search(library, "near_difficulty", song_name="1")["reference"]["variant"]
        == "cross.tja"
    )


def test_waiting_group_request_observes_disable(library, tmp_path):
    async def run():
        plugin = make_plugin(tmp_path, library)
        executor = plugin.query_executor
        body = {"id": "find_configuration", "args": {"pattern": "1212"}}
        async with executor._slots, executor._slots:
            waiting = asyncio.create_task(executor.run(body, group=True))
            await asyncio.sleep(0)
            plugin.query_registry.change(
                {"operation": "disable", "id": body["id"], "version": 1}, "admin"
            )
        with pytest.raises(QueryError, match="未启用"):
            await waiting
        assert (await executor.run(body))["state"] == "disabled"

    asyncio.run(run())


def test_independent_draft_rejects_overrides_and_limits_reloads(library, tmp_path):
    async def run():
        plugin = make_plugin(tmp_path, library)
        event = fake_event()
        plugin.cfg.update(
            registered_query_drafts_enabled=True, registered_query_draft_provider="main"
        )

        async def attempt(limit):
            return await plugin.query_drafts.generate(
                event, "preset", ["near_difficulty"], {"limit": limit}
            )

        with pytest.raises(QueryError, match="不同"):
            await attempt(1)
        assert not plugin.context.model_calls
        plugin.cfg["registered_query_draft_provider"] = "fake-draft"
        generated = []

        async def invalid(**kwargs):
            generated.append(kwargs)
            definition = dict(
                plugin.query_registry.get("near_difficulty")["definition"]
            )
            definition["id"] = "malformed"
            if len(generated) % 2:
                definition["state"] = "enabled"
            else:
                definition["steps"] = [
                    {"action": "search_scores", "inputs": ["owner_id"], "fixed": {}}
                ]
            return SimpleNamespace(completion_text=json.dumps(definition))

        plugin.context.llm_generate = invalid
        for limit in range(1, 7):
            with pytest.raises(QueryError, match="可验证"):
                await attempt(limit)
        plugin.query_drafts = DraftGenerator(
            plugin.query_registry, plugin.context, plugin.cfg
        )
        with pytest.raises(QueryError, match="已申请"):
            await attempt(1)
        with pytest.raises(QueryError, match="6 份"):
            await attempt(7)
        assert len(generated) == 6
        assert len(plugin.query_registry.list()) == 3

    asyncio.run(run())
