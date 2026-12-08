"""Loopback fixture serving the actual pages and AdminAPI against synthetic charts."""

import asyncio
import json
import sys
import tempfile
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from pytest import MonkeyPatch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_registered_queries import AdminAPI, make_library, make_plugin


async def serve(path):
    with MonkeyPatch.context() as patch:
        plugin = make_plugin(path, make_library(path, patch))
    current_request = ContextVar("current_request")
    qq_sends = []
    service_calls = []

    class AccountServiceProbe:
        def __getattr__(self, name):
            service_calls.append(name)
            raise AssertionError("Public debugger accessed account service: " + name)

    plugin.service = AccountServiceProbe()

    async def send_probe(*args, **kwargs):
        qq_sends.append((args, kwargs))

    plugin.context.send_message = send_probe

    class RequestProxy:
        def __getattr__(self, name):
            return getattr(current_request.get(), name)

    api = AdminAPI(
        plugin,
        SimpleNamespace(
            request=RequestProxy(),
            json_response=web.json_response,
            error_response=lambda message, status_code: web.json_response(
                {"message": message}, status=status_code
            ),
        ),
    )
    api.register()
    app = web.Application()
    calls = []

    def wrap(handler):
        async def dispatch(request):
            calls.append((request.method, request.path))
            state = current_request.set(
                SimpleNamespace(
                    username=request.headers.get("X-Test-User"),
                    headers=request.headers,
                    query=request.query,
                    content_type=request.content_type,
                    body=request.read,
                )
            )
            try:
                return await handler()
            finally:
                current_request.reset(state)

        return dispatch

    for endpoint, handler, methods, _ in plugin.context.registered_web_apis:
        if "/queries" in endpoint:
            app.router.add_route(methods[0], "/api" + endpoint, wrap(handler))

    async def assets(request):
        page, filename = request.match_info["page"], request.match_info["asset"]
        if page not in ("queries", "query-debug") or filename not in (
            "",
            "app.js",
            "style.css",
        ):
            raise web.HTTPNotFound()
        return web.FileResponse(ROOT / "pages" / page / (filename or "index.html"))

    async def audit(_):
        return web.json_response(
            {
                "model_requests": len(plugin.context.model_calls),
                "calls": calls,
                "qq_sends": len(qq_sends),
                "service_calls": service_calls,
            }
        )

    app.router.add_get("/{page:queries|query-debug}/{asset:.*}", assets)
    app.router.add_get("/test-audit", audit)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        print(
            json.dumps({"url": "http://127.0.0.1:" + str(runner.addresses[0][1])}),
            flush=True,
        )
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="rtlink-query-page-") as directory:
        asyncio.run(serve(Path(directory)))
