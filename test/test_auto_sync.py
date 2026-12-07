"""Calendar and plugin lifecycle regressions for automatic score sync."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_command_dispatch import main, mock
from test_sources import Client, payload

from account_identity import BOT_OWNER_ID
from auto_sync import BEIJING, SyncSchedule


@pytest.mark.parametrize(
    ("frequency", "after", "expected"),
    [
        ("daily", "2026-12-07T19:59+00:00", "2026-12-08T04:00"),
        ("daily", "2026-12-08T04:00", "2026-12-09T04:00"),
        ("weekly", "2026-12-07T03:59", "2026-12-07T04:00"),
        ("weekly", "2026-12-07T04:00", "2026-12-14T04:00"),
        ("monthly", "2027-01-31T04:00", "2027-02-28T04:00"),
        ("monthly", "2028-01-31T04:00", "2028-02-29T04:00"),
        ("monthly", "2028-02-29T04:00", "2028-03-31T04:00"),
        ("monthly", "2028-12-31T04:00", "2029-01-31T04:00"),
    ],
)
def test_schedule_next_run(frequency, after, expected):
    schedule = SyncSchedule.from_config(
        {"auto_sync_frequency": frequency, "auto_sync_month_day": 31}
    )
    after = datetime.fromisoformat(after)
    if after.tzinfo is None:
        after = after.replace(tzinfo=BEIJING)
    expected = datetime.fromisoformat(expected).replace(tzinfo=BEIJING)
    assert schedule.next_run(after) == expected


@pytest.mark.parametrize(
    "config",
    [
        {"auto_sync_frequency": "hourly"},
        {"auto_sync_time": "24:00"},
        {"auto_sync_time": "04:60"},
        {"auto_sync_frequency": "weekly", "auto_sync_weekday": "周八"},
        {"auto_sync_frequency": "monthly", "auto_sync_month_day": 32},
        {"auto_sync_frequency": "monthly", "auto_sync_month_day": True},
    ],
)
def test_schedule_rejects_invalid_settings(config):
    with pytest.raises(ValueError):
        SyncSchedule.from_config(config)


def test_configuration_defaults_match_scheduler():
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    pairs = json.loads(schema_path.read_bytes(), object_pairs_hook=list)
    schema = {key: dict(item) for key, item in pairs}
    assert len(schema) == len(pairs)
    defaults = {
        key: item["default"]
        for key, item in schema.items()
        if key.startswith("auto_sync_")
    }
    assert defaults["auto_sync_enabled"] is False
    assert SyncSchedule.from_config(defaults) == SyncSchedule.from_config({})
    for weekday in schema["auto_sync_weekday"]["options"]:
        SyncSchedule.from_config(
            {"auto_sync_frequency": "weekly", "auto_sync_weekday": weekday}
        )


def test_plugin_scheduled_sync_continues_after_failure_and_refreshes_both_sources(
    tmp_path, monkeypatch
):
    async def run():
        config = {"chart_library_auto_install": False}
        plugin = main.RTLinkPlugin(mock.Context(), config)
        try:
            await plugin.initialize()
            assert plugin.auto_sync is None
            config.update(auto_sync_enabled=True, auto_sync_time="invalid")
            await plugin.initialize()
            assert plugin.auto_sync is None

            config["auto_sync_time"] = "04:00"
            binding = {"apikey": "synthetic-key", "player_id": "001234", "server": "cn"}
            plugin._kv.update(
                bindings={"broken": {**binding, "apikey": "broken"}, "qq": binding},
                bindings_sakura={"qq": binding, BOT_OWNER_ID: binding},
                active_sources={"qq": "sakura"},
            )
            kinoko = Client(payload(plugin.charts))
            broken = Client(payload(plugin.charts))
            broken.fail = True
            sakura = Client(payload(plugin.charts, 1000000))
            services = plugin.service.services
            monkeypatch.setattr(
                services["kinoko"],
                "_client_factory",
                lambda key: broken if key == "broken" else kinoko,
            )
            monkeypatch.setattr(services["sakura"], "_client_factory", lambda _: sakura)

            completed = asyncio.Event()
            batch = plugin.service.sync_bound_scores
            calls = []

            async def sync(stop, logger):
                calls.append(1)
                await batch(stop, logger)
                completed.set()

            monkeypatch.setattr(plugin.service, "sync_bound_scores", sync)
            next_run = SyncSchedule.next_run
            monkeypatch.setattr(
                SyncSchedule,
                "next_run",
                lambda self, after: next_run(self, after) if calls else after,
            )
            await plugin.initialize()
            task = plugin.auto_sync._task
            await plugin.initialize()
            assert plugin.auto_sync._task is task
            await asyncio.wait_for(completed.wait(), timeout=10)
            assert calls == [1]
            assert kinoko.calls == broken.calls == sakura.calls == 2
            assert not plugin.db.get_scores("broken")
            assert plugin.db.get_scores("qq")
            assert plugin.db.get_rating_cache("qq")
            assert plugin.sakura_db.get_rating_cache("qq")
            assert plugin.sakura_db.get_rating_cache(BOT_OWNER_ID)
            assert await plugin.service.current_source("qq") == "sakura"
        finally:
            await asyncio.wait_for(plugin.terminate(), timeout=10)
        assert task.done()

    monkeypatch.setattr(main.StarTools, "get_data_dir", lambda _: tmp_path)
    asyncio.run(run())


def test_shutdown_waits_for_current_account_and_skips_the_rest(tmp_path, monkeypatch):
    async def run():
        plugin = main.RTLinkPlugin(
            mock.Context(),
            {"chart_library_auto_install": False, "auto_sync_enabled": True},
        )
        plugin._kv["bindings"] = {
            "first": {"apikey": "fake"},
            "second": {"apikey": "fake"},
        }
        entered, release = asyncio.Event(), asyncio.Event()
        refreshed = []

        async def force_update(owner):
            refreshed.append(owner)
            entered.set()
            await release.wait()
            plugin.db.kv_set("last_owner", owner)
            return True, ""

        monkeypatch.setattr(
            plugin.service.services["kinoko"], "force_update", force_update
        )
        monkeypatch.setattr(
            SyncSchedule,
            "next_run",
            lambda self, after: after + timedelta(days=1) if refreshed else after,
        )
        await plugin.initialize()
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            close = asyncio.create_task(plugin.terminate())
            await asyncio.wait_for(plugin.auto_sync._stop.wait(), timeout=5)
            assert not close.done()
        finally:
            release.set()
        await asyncio.wait_for(close, timeout=5)
        assert refreshed == ["first"]

    monkeypatch.setattr(main.StarTools, "get_data_dir", lambda _: tmp_path)
    asyncio.run(run())
