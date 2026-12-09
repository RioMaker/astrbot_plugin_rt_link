"""Exercise the real Dashboard routes against isolated synthetic player data."""

import asyncio
import base64
import json
import sys
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image
from test_account_admin import make_web_api
from test_command_dispatch import main, mock
from test_sources import setup_services

import medal_art
from account_identity import BOT_OWNER_ID
from service import RATING_ALGORITHM_VERSION, RATING_CACHE_SCHEMA, MemoryBindingsStore


@pytest.fixture
def dashboard(tmp_path):
    # No chart library or network calls are needed for the account projection.
    charts = {(1, 4): {"totalNotes": 20}}
    router, kinoko, sakura = setup_services(tmp_path, charts)
    api, web, routes = make_web_api(router)
    api.plugin.context.get_config = lambda: {"dashboard": {"username": "admin"}}
    handlers = {
        path.removeprefix("/rt_link/admin/"): handler for path, handler, _, _ in routes
    }
    try:
        yield router, web.request, handlers
        assert kinoko.calls == sakura.calls == 0
    finally:
        api.close()
        for service in router.services.values():
            service.db.close()


def test_medal_management_requires_dashboard_admin(dashboard):
    async def run():
        router, request, handlers = dashboard
        await router.medals.backfill()
        read, change, preview, users = (
            handlers[key]
            for key in ("medals", "medals/change", "medals/animation", "medals/users")
        )
        request.raw = b'{"action":"revoke","id":"bound"}'
        for username, status in [(None, 401), ("api_key:admin", 403), ("guest", 403)]:
            request.username = username
            assert (await read())[1] == status
            assert (await change())[1] == status
            assert (await preview())[1] == status
            assert (await users())[1] == status
        request.username = "admin"
        request.query = {"owner_id": "qq"}
        assert (await read())[1] == 400
        assert (await change())[1] == 400
        assert (await preview())[1] == 400
        assert (await users())[1] == 400
        request.query = {}
        for data in [
            {"action": "revoke", "id": "bound", "owner_id": "qq"},
            {"action": "grant", "id": "bound", "owners": ["qq"]},
            {"action": "delete", "id": ["bound"]},
            {"action": "animation", "id": "bound", "template": "../other.gif"},
            {
                "action": "animation",
                "id": "bound",
                "template": "gold_toss",
                "gif": "external",
            },
            {
                "action": "create",
                "name": "越界",
                "description": "",
                "kind": "event",
                "icon": "../apikey.key",
                "enabled": True,
                "threshold": 0,
            },
        ]:
            request.raw = json.dumps(data).encode()
            assert (await change())[1] == 400
        catalog, status, headers = await read()
        assert status == 200 and headers == {"Cache-Control": "no-store"}
        assert [(row["id"], row["holder_count"]) for row in catalog["items"]] == [
            ("bound", 1)
        ]
        assert {art["id"] for art in catalog["arts"]} == {
            "bound",
            "rating",
            "sync",
            "event",
        }
        assert "qq" not in json.dumps(catalog["items"])

    asyncio.run(run())


def test_dashboard_searches_known_players_and_changes_one_award(dashboard):
    async def run():
        router, request, handlers = dashboard
        router.known_store = MemoryBindingsStore(
            {
                "qq": {"nickname": "太鼓玩家"},
                "former": {"nickname": "老玩家"},
                BOT_OWNER_ID: {"nickname": "可可子"},
            }
        )
        medal_id = (
            await router.medals.manage(
                {
                    "action": "create",
                    "kind": "sync",
                    "name": "坚持练习",
                    "icon": "sync",
                    "description": "",
                    "threshold": 20,
                    "enabled": False,
                }
            )
        )["id"]

        async def search(query):
            request.query = {"id": medal_id, "q": query}
            result, status, _ = await handlers["medals/users"]()
            assert status == 200
            return result["items"]

        async def change(action, owner, **extra):
            request.query = {}
            body = {"action": action, "id": medal_id, "owner_id": owner, **extra}
            request.raw = json.dumps(body).encode()
            return await handlers["medals/change"]()

        former = {"owner_id": "former", "name": "老玩家", "owns_medal": False}
        assert await search("老玩家") == [former]
        assert await search("可可子") == []
        assert (await change("grant_user", "missing"))[1] == 404
        assert (await change("grant_user", BOT_OWNER_ID))[1] == 400
        assert (await change("grant_user", ["former"]))[1] == 400
        assert (await change("grant_user", "former", owners=["qq"]))[1] == 400

        result, status, _ = await change("grant_user", "former")
        assert status == 200 and result["affected"] == 1
        assert (await change("grant_user", "former"))[0]["affected"] == 0
        assert await search("former") == [{**former, "owns_medal": True}]
        assert await search("001234") == [
            {"owner_id": "qq", "name": "太鼓玩家", "owns_medal": False}
        ]
        request.query = {"owner_id": "former"}
        profile, status, _ = await handlers["account"]()
        assert status == 200
        assert [(item["id"], item["serial"]) for item in profile["medals"]] == [
            (medal_id, 1)
        ]
        medal = (await router.medals.catalog())[1]
        assert medal["holder_count"] == 1 and not medal["enabled"]

        result, status, _ = await change("revoke_user", "former")
        assert status == 200 and result["affected"] == 1
        assert await search("former") == [former]
        request.query = {"id": "deleted"}
        assert (await handlers["medals/users"]())[1] == 400

    asyncio.run(run())


def test_dashboard_saves_the_gif_used_by_both_chat_commands(dashboard, monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "astrbot.api.message_components",
        SimpleNamespace(Image=SimpleNamespace(fromBytes=bytes)),
    )

    def unexpected_render(*args):
        pytest.fail("Playback and preview must only read the saved GIF")

    async def run():
        router, request, handlers = dashboard
        plugin = object.__new__(main.RTLinkPlugin)
        plugin.service = router
        await router.medals.backfill()

        async def play(message, private=False, *, owner="qq"):
            event = mock.AstrMessageEvent(owner, private, False, message)
            event.chain_result = lambda chain: chain[0]
            handler = (
                plugin.rtlink if message.startswith("/rtlink") else plugin.medals_cmd
            )
            (reply,) = [reply async for reply in handler(event)]
            return reply

        catalog = (await handlers["medals"]())[0]
        assert catalog["items"][0]["number"] == "1"
        assert catalog["items"][0]["animation_template"] == ""
        assert catalog["animation_templates"] == [
            {"id": "gold_toss", "name": "三维抛落"}
        ]
        assert "尚未配置" in await play("/勋章 #1")

        request.raw = b'{"action":"animation","id":"bound","template":"gold_toss"}'
        assert (await handlers["medals/change"]())[1] == 200
        monkeypatch.setattr(medal_art, "render_animation", unexpected_render)
        request.raw = b'{"action":"animation","id":"bound","template":"gold_flip"}'
        assert (await handlers["medals/change"]())[1] == 200
        request.query = {"number": "1"}
        data, status, _ = await handlers["medals/animation"]()
        assert status == 200
        prefix, encoded = data["image"].split(",", 1)
        assert prefix == "data:image/gif;base64"
        gif = base64.b64decode(encoded)
        with Image.open(BytesIO(gif)) as image:
            assert image.format == "GIF" and image.is_animated
            assert image.size == (224, 224) and image.n_frames == 66
            front = image.convert("RGB").tobytes()
            image.seek(24)
            assert image.convert("RGB").tobytes() != front
        assert await play("/勋章 #1") == gif
        assert await play("/rtlink 勋章 ＃１", private=True) == gif
        denied = "你还没有获得这枚勋章，无法播放动画。"
        assert await play("/勋章 #1", owner="unbound") == denied
        assert await play("/rtlink 勋章 #1", private=True, owner="unbound") == denied
        assert "没有编号" in await play("/勋章 #999")
        assert "编号无效" in await play("/勋章 #0")
        assert "编号无效" in await play("/勋章 #9999999999999999999")
        assert (await router.unbind("qq"))[0]
        assert await play("/勋章 #1") == gif

        request.query = {}
        request.raw = b'{"action":"revoke","id":"bound"}'
        assert (await handlers["medals/change"]())[1] == 200
        assert await play("/勋章 #1") == denied
        request.query = {"number": "1"}
        assert (await handlers["medals/animation"]())[0] == data

    asyncio.run(run())


def test_medal_management_and_profile_share_the_same_awards(dashboard):
    async def run():
        router, request, handlers = dashboard
        router.services["kinoko"].db.put_rating_cache(
            "qq",
            {
                "meta": {"playerId": "001234", "server": "cn"},
                "summary": {"rating": 1234.56},
                "ratingAlgorithmVersion": RATING_ALGORITHM_VERSION,
                "_cacheSchema": RATING_CACHE_SCHEMA,
            },
        )

        async def post(action, **fields):
            request.raw = json.dumps({"action": action, **fields}).encode()
            result, status, _ = await handlers["medals/change"]()
            assert status == 200 and result["message"]
            return result

        async def profile():
            request.query = {"owner_id": "qq"}
            result, status, _ = await handlers["account"]()
            request.query = {}
            assert status == 200 and result["rating"] == 1234.56
            assert "tk_test" not in json.dumps(result)
            assert {art["id"] for art in result["arts"]} == {
                item["icon"] for item in result["medals"]
            }
            return {item["id"]: item for item in result["medals"]}

        row = (await handlers["users"]())[0]["items"][0]
        assert "medals" not in row and "arts" not in row
        assert set(await profile()) == {"bound"}
        definition = {
            "name": "冬日鼓会",
            "description": "限时纪念",
            "kind": "event",
            "threshold": 0,
            "icon": "event",
            "enabled": True,
        }
        key = (await post("create", **definition))["id"]
        assert key not in await profile()
        assert (await post("grant", id=key))["affected"] == 1
        award = (await profile())[key]
        assert award["serial"] == 1
        assert award["name"] == definition["name"] and award["awarded_at"]
        definition.update(name="冬日祭", icon="sync")
        await post("update", id=key, **definition)
        request.raw = b'{"owner_id":"qq","source":"kinoko","action":"select"}'
        updated = (await handlers["action"]())[0]["account"]
        assert updated["arts"]
        medal = next(item for item in updated["medals"] if item["id"] == key)
        assert medal["icon"] == "sync" and medal["name"] == "冬日祭"
        assert medal["awarded_at"] == award["awarded_at"]
        assert medal["serial"] == award["serial"]
        assert (await post("revoke", id=key))["affected"] == 1
        assert key not in await profile()
        await post("grant", id=key)
        assert (await profile())[key]["serial"] == 2
        await post("delete", id=key)
        assert key not in await profile()
        assert all(
            item["id"] != key for item in (await handlers["medals"]())[0]["items"]
        )

    asyncio.run(run())


def test_bad_medal_storage_does_not_mask_completed_account_action(dashboard):
    async def run():
        router, request, handlers = dashboard

        async def unavailable(owner):
            raise OSError("sensitive storage details")

        router.medals.owned = unavailable
        request.raw = b'{"owner_id":"qq","source":"kinoko","action":"select"}'
        result, status, _ = await handlers["action"]()
        assert status == 200 and result["account"]["medals_error"]
        assert "sensitive" not in json.dumps(result)
        assert (await router.selection_store.load())["qq"] == "kinoko"

    asyncio.run(run())
