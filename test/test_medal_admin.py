"""Exercise the real Dashboard routes against isolated synthetic player data."""

import asyncio
import json

import pytest
from test_account_admin import make_web_api
from test_sources import setup_services

from service import RATING_ALGORITHM_VERSION, RATING_CACHE_SCHEMA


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


def test_medal_management_is_global_and_requires_dashboard_admin(dashboard):
    async def run():
        router, request, handlers = dashboard
        await router.medals.backfill()
        read, change = handlers["medals"], handlers["medals/change"]
        request.raw = b'{"action":"revoke","id":"bound"}'
        for username, status in [(None, 401), ("api_key:admin", 403), ("guest", 403)]:
            request.username = username
            assert (await read())[1] == status
            assert (await change())[1] == status
        request.username = "admin"
        request.query = {"owner_id": "qq"}
        assert (await read())[1] == 400
        assert (await change())[1] == 400
        request.query = {}
        for data in [
            {"action": "revoke", "id": "bound", "owner_id": "qq"},
            {"action": "grant", "id": "bound", "owners": ["qq"]},
            {"action": "delete", "id": ["bound"]},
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
