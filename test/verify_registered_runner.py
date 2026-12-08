"""End-to-end query delivery through AstrBot 4.29.4, with fake I/O only.

Run in an environment with AstrBot 4.29.4 installed and pass the path to an
indexed public chart library. This test does not start AstrBot or a QQ adapter.
"""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from copy import copy
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def verify(chart_library, directory):
    # AstrBot imports initialize local persistence. Keep it in our scratch dir.
    os.environ["ASTRBOT_ROOT"] = str(directory)
    import astrbot
    from astrbot.api.event import AstrMessageEvent
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from astrbot.core.astr_agent_hooks import MainAgentHooks
    from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
    from astrbot.core.platform.astrbot_message import (
        AstrBotMessage,
        Group,
        MessageMember,
    )
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.provider.entities import LLMResponse, ProviderRequest, TokenUsage
    from astrbot.core.provider.register import llm_tools
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.star_handler import star_handlers_registry

    import main
    from chart_library import ChartLibrary
    from query_drafts import TOOL_NAME, DraftGenerator
    from registered_queries import QueryExecutor, QueryRegistry, render_group_result

    assert astrbot.__version__ == "4.29.4", astrbot.__version__
    metadata = star_handlers_registry.get_handlers_by_module_name(main.__name__)
    command_names = {
        filter_.command_name
        for handler in metadata
        for filter_ in handler.event_filters
        if isinstance(filter_, CommandFilter)
    }
    assert command_names == {"rtlink"}

    class FakeEvent(AstrMessageEvent):
        def __init__(self, failed=False):
            message = AstrBotMessage()
            message.type = MessageType.GROUP_MESSAGE
            message.group = Group("test-group")
            message.sender = MessageMember("mock-user")
            message.message = []
            message.self_id = "mock-bot"
            message.message_id = "mock-msg"
            message.session_id = "test-group"
            message.message_str = "查配置"
            super().__init__(
                message.message_str,
                message,
                PlatformMetadata("fake", "In-memory transport", "test"),
                "test-group",
            )
            self.attempts = []
            self.delivered = []
            self.failed = failed

        async def send(self, message):
            self.attempts.append(message.get_plain_text())
            if self.failed:
                raise OSError("synthetic send failure")
            self.delivered.append(message.get_plain_text())

    class FakeProvider:
        def __init__(self, tools, expected_requests=1):
            self.tools = tools
            self.expected_requests = expected_requests
            self.requests = []
            self.provider_config = {"id": "fake-main"}

        async def text_chat(self, **kwargs):
            self.requests.append(kwargs)
            if len(self.requests) > self.expected_requests:
                raise AssertionError("unexpected follow-up model request")
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=[name for name, _ in self.tools],
                tools_call_args=[args for _, args in self.tools],
                tools_call_ids=[f"tool-{i}" for i in range(len(self.tools))],
                usage=TokenUsage(input_other=10, output=5),
            )

    plugin = object.__new__(main.RTLinkPlugin)
    plugin.context = SimpleNamespace()
    plugin.cfg = {}
    plugin.query_registry = QueryRegistry(directory / "registry.sqlite3")
    plugin.query_executor = QueryExecutor(
        plugin.query_registry, ChartLibrary(chart_library)
    )
    plugin.query_drafts = DraftGenerator(
        plugin.query_registry, plugin.context, plugin.cfg
    )
    tool = copy(llm_tools.get_func(main.REGISTERED_QUERY_TOOL))
    assert tool.parameters["properties"]["args"]["type"] == "object"
    tool.handler = plugin.query_rtlink_registered
    legacy = copy(llm_tools.get_func("query_rtlink"))
    legacy.handler = plugin.query_rtlink
    assert llm_tools.get_func(TOOL_NAME) is None

    args = {
        "query_id": "find_configuration",
        "args": {"pattern": "11121211", "bpm": 180},
    }

    async def cases():
        import secrets

        import httpx
        import jwt
        from astrbot.api import web
        from astrbot.dashboard.api.plugins import router
        from astrbot.dashboard.responses import ApiError
        from fastapi import FastAPI

        from account_admin import AdminAPI

        routes = []
        plugin.service = None
        plugin.context.get_config = lambda: {"dashboard": {"username": "admin"}}
        plugin.context.register_web_api = lambda *args: routes.append(args)
        AdminAPI(plugin, web).register()
        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.state.core_lifecycle = SimpleNamespace(
            star_context=SimpleNamespace(registered_web_apis=routes)
        )
        app.state.jwt_secret = secrets.token_hex(32)

        @app.exception_handler(ApiError)
        async def host_error(request, error):
            return web.error_response(error.message, status_code=error.status_code)

        class FakeKeyStore:
            async def get_active_api_key_by_hash(self, key_hash):
                return SimpleNamespace(key_id="fixture", scopes=["plugin"])

            async def touch_api_key(self, key_id):
                pass

        app.state.db = FakeKeyStore()
        headers = {}
        for name in ("admin", "other"):
            token = jwt.encode(
                {"username": name}, app.state.jwt_secret, algorithm="HS256"
            )
            headers[name] = {"Authorization": "Bearer " + token}
        path = "/api/v1/plugins/extensions/rt_link/admin/queries"
        body = {"id": args["query_id"], "args": args["args"]}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            for identity, code in [
                ({}, 401),
                (headers["other"], 403),
                ({"X-API-Key": "fixture"}, 403),
            ]:
                assert (await client.get(path, headers=identity)).status_code == code
            assert (await client.get(path, headers=headers["admin"])).status_code == 200
            for scope in ("group_id", "owner_id"):
                reply = await client.post(
                    path + "/run",
                    headers=headers["admin"],
                    params={scope: "other"},
                    json=body,
                )
                assert reply.status_code == 400
            response = await client.post(
                path + "/run", headers=headers["admin"], json=body
            )
            assert response.status_code == 200, response.text
            expected = render_group_result(response.json())
        print(
            "v4.29.4 Dashboard ASGI: admin JWT=200, anonymous=401, foreign login/scoped key=403, scope=400"
        )
        assert "击/秒" in expected
        wrong_gateway = (
            legacy.name,
            {"queries": [{"tool": "find_configuration"}], "export": True},
        )
        for label, failed, schema, calls, expect_card in (
            ("single", False, "full", [(tool.name, args)], True),
            (
                "skills_like parameter requery",
                False,
                "skills_like",
                [(tool.name, args)],
                True,
            ),
            ("missing arguments", False, "full", [(tool.name, {})], False),
            (
                "foreign account",
                False,
                "full",
                [(tool.name, {**args, "args": {"owner_id": "other"}})],
                False,
            ),
            ("misrouted legacy only", False, "full", [wrong_gateway], False),
            (
                "misrouted legacy first",
                False,
                "full",
                [wrong_gateway, (tool.name, args)],
                True,
            ),
            (
                "misrouted legacy last",
                False,
                "full",
                [(tool.name, args), wrong_gateway],
                True,
            ),
            (
                "same-response duplicate and sibling",
                False,
                "full",
                [
                    (tool.name, args),
                    (tool.name, args),
                    ("other_terminal", {}),
                ],
                True,
            ),
            (
                "send failure and duplicate",
                True,
                "full",
                [(tool.name, args), (tool.name, args)],
                True,
            ),
        ):
            event = FakeEvent(failed=failed)
            sibling_calls = []

            async def other_terminal(current, received=sibling_calls):
                received.append(current)

            sibling = FunctionTool(
                name="other_terminal",
                description="Synthetic sibling tool.",
                parameters={"type": "object"},
                handler=other_terminal,
            )
            expected_requests = 2 if schema == "skills_like" else 1
            provider = FakeProvider(calls, expected_requests)
            request = ProviderRequest(
                prompt="查配置", func_tool=ToolSet([tool, legacy, sibling])
            )
            await plugin.registered_query_catalog(event, request)
            assert request.func_tool.get_tool(TOOL_NAME) is None
            runner = ToolLoopAgentRunner()
            hooks = MainAgentHooks()
            await runner.reset(
                provider=provider,
                request=request,
                run_context=ContextWrapper(
                    context=SimpleNamespace(event=event, context=plugin.context)
                ),
                tool_executor=FunctionToolExecutor(),
                agent_hooks=hooks,
                tool_schema_mode=schema,
                streaming=False,
            )
            async for _ in runner.step_until_done(4):
                pass
            assert runner.done() and len(provider.requests) == expected_requests
            assert event.attempts == ([expected] if expect_card else [])
            assert event.delivered == ([expected] if expect_card and not failed else [])
            status = event.get_extra("rtlink_registered_status")
            assert status and len(status) < 80
            for content in (
                runner.run_context.messages,
                [req.get("contexts") for req in provider.requests],
            ):
                assert expected not in repr(content) and status not in repr(content)
            assert not (event.get_result() and event.get_result().chain)
            assert len(sibling_calls) == int(
                any(name == "other_terminal" for name, _ in calls)
            )
            print(
                f"{label}: main_requests={len(provider.requests)}, send_attempts={len(event.attempts)}, delivered={len(event.delivered)}"
            )

        # The v4.29.4 runner dispatches a same-response tool list in order.
        # Also exercise overlapping invocations on a single event, before I/O finishes.
        event = FakeEvent()
        await plugin.registered_query_catalog(
            event, ProviderRequest(func_tool=ToolSet([tool]))
        )
        await asyncio.gather(*(tool.handler(event, **args) for _ in range(3)))
        assert event.attempts == event.delivered == [expected]
        print("concurrent handlers: send_attempts=1, delivered=1")

        drafts = []

        async def generate(**kwargs):
            drafts.append(kwargs)
            return SimpleNamespace(
                completion_text=json.dumps(
                    {
                        "id": "ura_near",
                        "name": "里谱参考曲",
                        "description": "列出里谱参考曲。",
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

        async def provider_id(_):
            return "fake-main"

        plugin.cfg.update(
            registered_query_drafts_enabled=True,
            registered_query_draft_provider="fake-draft",
        )
        plugin.context.llm_generate = generate
        plugin.context.get_current_chat_provider_id = provider_id
        event = FakeEvent()
        request = ProviderRequest(prompt="保存里谱筛选草稿", func_tool=ToolSet([tool]))
        await plugin.registered_query_catalog(event, request)
        assert request.func_tool.get_tool(TOOL_NAME) is not None
        provider = FakeProvider(
            [
                (
                    TOOL_NAME,
                    {
                        "kind": "preset",
                        "actions": ["near_difficulty"],
                        "fixed": {"match_level": 5},
                    },
                )
            ]
        )
        runner = ToolLoopAgentRunner()
        await runner.reset(
            provider=provider,
            request=request,
            run_context=ContextWrapper(
                context=SimpleNamespace(event=event, context=plugin.context)
            ),
            tool_executor=FunctionToolExecutor(),
            agent_hooks=MainAgentHooks(),
            streaming=False,
        )
        async for _ in runner.step_until_done(4):
            pass
        assert runner.done() and len(provider.requests) == len(drafts) == 1
        assert not event.attempts and "待审核" in event.get_extra(
            "rtlink_registered_status"
        )
        saved = plugin.query_registry.get("ura_near")
        assert saved["state"] == "draft" and saved["origin"]["kind"] == "ai"
        assert (
            drafts[0]["chat_provider_id"] == "fake-draft" and "tools" not in drafts[0]
        )
        print(
            "draft opt-in: main_requests=1, draft_requests=1, send_attempts=0, state=draft"
        )

    asyncio.run(cases())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path, required=True)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlink-real-runner-") as temporary:
        verify(options.library.resolve(), Path(temporary))
