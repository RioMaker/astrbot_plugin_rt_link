"""Calendar and plugin lifecycle regressions for automatic score sync."""

import asyncio
import io
import json
import urllib.error
from datetime import datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_command_dispatch import main, mock
from test_sources import Client, payload, setup_services

import source_service
from account_admin import AccountAdmin, AdminError
from account_identity import BOT_OWNER_ID
from api_client import KinokoAPIError, KinokoClient, retry_after_seconds
from auto_sync import BEIJING, SyncProgress, SyncSchedule
from sakura_client import SakuraAPIError, SakuraClient, SakuraMaintenanceError
from storage import ScoreDatabase, load_charts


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
        {"auto_sync_interval_seconds": True},
        {"auto_sync_interval_seconds": 0},
        {"auto_sync_interval_seconds": 301},
        {"auto_sync_interval_seconds": "20"},
        {"auto_sync_max_retries": -1},
        {"auto_sync_max_retries": True},
        {"auto_sync_max_retries": 11},
        {"auto_sync_max_retries": "0"},
        {"auto_sync_max_retries": 1.5},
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
    assert defaults["auto_sync_interval_seconds"] == 10
    assert defaults["auto_sync_max_retries"] == 3
    assert dict(schema["auto_sync_max_retries"]["slider"]) == {"min": 0, "max": 10, "step": 1}
    assert SyncSchedule.from_config(defaults) == SyncSchedule.from_config({})
    for weekday in schema["auto_sync_weekday"]["options"]:
        SyncSchedule.from_config(
            {"auto_sync_frequency": "weekly", "auto_sync_weekday": weekday}
        )


def test_plugin_scheduled_sync_continues_after_failure_and_refreshes_both_sources(
    tmp_path, monkeypatch
):
    async def run():
        class Config(dict):
            pass

        config = Config(chart_library_auto_install=False, auto_sync_max_retries=1)
        config.schema = {"auto_sync_enabled": {"hint": ""}}
        plugin = main.RTLinkPlugin(mock.Context(), config)
        try:
            await plugin.initialize()
            assert plugin.auto_sync is None
            assert "暂无全员同步日志" in config.schema["auto_sync_enabled"]["hint"]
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

            async def sync(stop, logger, **kwargs):
                calls.append(1)
                assert kwargs["interval_seconds"] == 10
                assert kwargs["max_retries"] == 1
                await batch(stop, logger, **kwargs)
                completed.set()

            async def skip_wait(stop, seconds):
                return stop.is_set()

            monkeypatch.setattr(source_service, "_wait_for_stop", skip_wait)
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
            await asyncio.wait_for(plugin.auto_sync.close(), timeout=10)
            assert calls == [1]
            hint = config.schema["auto_sync_enabled"]["hint"]
            assert "定时" in hint and "成功 3，失败 1" in hint and "菌菌 1234" in hint
            assert "broken" not in hint and "001234" not in hint and "synthetic-key" not in hint
            assert "最近一轮" not in str(dict(config))
            config.schema["auto_sync_enabled"]["hint"] = ""
            await plugin._refresh_sync_hint()
            assert config.schema["auto_sync_enabled"]["hint"] == hint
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


@pytest.mark.parametrize("manual", [False, True])
def test_shutdown_waits_for_current_account_and_skips_the_rest(tmp_path, monkeypatch, manual):
    async def run():
        plugin = main.RTLinkPlugin(
            mock.Context(),
            {"chart_library_auto_install": False, "auto_sync_enabled": not manual},
        )
        plugin._kv["bindings"] = {
            "first": {"apikey": "fake"},
            "second": {"apikey": "fake"},
        }
        entered, release = asyncio.Event(), asyncio.Event()
        refreshed = []

        async def force_update(owner, *, attempt):
            refreshed.append(owner)
            entered.set()
            await release.wait()
            plugin.db.kv_set("last_owner", owner)
            return True, ""

        monkeypatch.setattr(
            plugin.service.services["kinoko"], "force_update", force_update
        )
        monkeypatch.setattr(SyncSchedule, "rotation", lambda self, at: 0)
        monkeypatch.setattr(
            SyncSchedule,
            "next_run",
            lambda self, after: after + timedelta(days=1) if refreshed else after,
        )
        await plugin.initialize()
        try:
            if manual:
                plugin.sync_runner.start(SyncSchedule.for_manual_run(plugin.cfg))
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert plugin.sync_runner.start(SyncSchedule.for_manual_run(plugin.cfg)) is None
            close = asyncio.create_task(plugin.terminate())
            await asyncio.wait_for(plugin.sync_runner._stop.wait(), timeout=5)
            assert not close.done()
        finally:
            release.set()
        await asyncio.wait_for(close, timeout=5)
        assert refreshed == ["first"]
        assert plugin.sync_runner.current is None

    monkeypatch.setattr(main.StarTools, "get_data_dir", lambda _: tmp_path)
    asyncio.run(run())


def test_timer_skips_overlapping_manual_batch_and_keeps_next_schedule(scheduled, monkeypatch):
    router, _, _, logger, messages = scheduled

    async def run():
        active, release, next_tick = asyncio.Event(), asyncio.Event(), asyncio.Event()
        schedule = SyncSchedule.from_config({})
        executions = []

        async def batch(stop, logger, **options):
            executions.append(options["progress"].trigger)
            active.set()
            await release.wait()
            assert not stop.is_set()

        async def complete():
            executions.append("done")

        def next_run(self, after):
            if not next_tick.is_set():
                next_tick.set()
                return after
            return after + timedelta(days=1)

        monkeypatch.setattr(router, "sync_bound_scores", batch)
        monkeypatch.setattr(SyncSchedule, "next_run", next_run)
        runner = main.ScoreSyncRunner(router, logger, complete)
        manual = runner.start(schedule)
        await active.wait()
        timer = main.AutoScoreSync(schedule, runner, logger)
        timer.start()
        await asyncio.wait_for(next_tick.wait(), timeout=3)
        await timer.close()
        assert not manual.done() and any("跳过重叠" in msg for msg in messages)
        release.set()
        await manual
        assert executions == ["manual", "done"]
        assert not runner.status()["running_since"] and not runner.error

    asyncio.run(run())


def test_failed_manual_batch_releases_slot_and_redacts_internal_errors(scheduled, monkeypatch):
    router, _, _, logger, messages = scheduled

    async def run():
        schedule = SyncSchedule.for_manual_run({})
        original = router.sync_bound_scores

        async def fail(*args, **kwargs):
            raise OSError("private-error-detail")

        async def complete():
            messages.append("updated")

        runner = main.ScoreSyncRunner(router, logger, complete)
        monkeypatch.setattr(router, "sync_bound_scores", fail)
        await runner.start(schedule)
        assert runner.status()["sync_error"] and not runner.status()["running_since"]
        assert "private-error-detail" not in str(messages) + str(runner.status())
        assert "updated" not in messages
        monkeypatch.setattr(router, "sync_bound_scores", original)
        await runner.start(schedule)
        assert not runner.status()["sync_error"] and "updated" in messages

    asyncio.run(run())


@pytest.mark.parametrize("frequency", ["daily", "weekly", "monthly"])
def test_rotation_advances_by_schedule_even_across_restart(frequency):
    config = {"auto_sync_frequency": frequency, "auto_sync_month_day": 31}
    schedule = SyncSchedule.from_config(config)
    first = schedule.next_run(datetime(2026, 12, 20, tzinfo=BEIJING))
    second = schedule.next_run(first)
    assert SyncSchedule.from_config(config).rotation(second) == schedule.rotation(first) + 1


def test_transport_retry_metadata_from_http_status_and_date(monkeypatch):
    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                request.full_url, 429, "busy", {"Retry-After": "93"}, io.BytesIO(b"{}")
            )

    monkeypatch.setattr("urllib.request.build_opener", lambda *args: Opener())
    for fetch, exc in (
        (KinokoClient("tk_fake").kinoko, KinokoAPIError),
        (SakuraClient("s" * 48).fetch, SakuraAPIError),
    ):
        with pytest.raises(exc) as caught:
            fetch()
        assert caught.value.temporary and caught.value.status == 429
        assert caught.value.retry_after == 93
    later = datetime.now(BEIJING) + timedelta(seconds=90)
    assert 87 <= retry_after_seconds({"Retry-After": format_datetime(later)}) <= 91
    assert retry_after_seconds({"Retry-After": "bad header"}) is None
    assert retry_after_seconds(None) is None


@pytest.fixture
def scheduled(tmp_path):
    router, kinoko, sakura = setup_services(tmp_path, load_charts("resource/charts.v1.json.gz"))
    messages = []
    logger = SimpleNamespace(info=messages.append, warning=messages.append)
    try:
        yield router, kinoko, sakura, logger, messages
    finally:
        for service in router.services.values():
            service.db.close()


@pytest.mark.parametrize(
    ("body", "code", "maintenance"),
    [
        (b'{"code":"TAIKO_MAINTENANCE","message":"private"}', 503, True),
        (b'{"code":"TAIKO_MAINTENANCE"}', 401, False),
        (b'{"code":"UNAVAILABLE","message":"TAIKO_MAINTENANCE"}', 503, False),
        (b'{"code":"TAIKO_MAINTENANCE","data":"' + b"x" * 5000 + b'"}', 503, False),
        (b"not json", 503, False),
    ],
)
def test_sakura_recognizes_only_explicit_maintenance(monkeypatch, body, code, maintenance):
    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                request.full_url, code, "private", {"Retry-After": "900"}, io.BytesIO(body)
            )

    monkeypatch.setattr("urllib.request.build_opener", lambda *args: Opener())
    with pytest.raises(SakuraAPIError) as caught:
        SakuraClient("s" * 48).fetch()
    error = caught.value
    assert isinstance(error, SakuraMaintenanceError) is maintenance
    assert error.retry_after == 900 and error.status == code
    assert "private" not in str(error) and "s" * 48 not in str(error)
    assert ("15 分钟" in str(error)) is maintenance


def test_sakura_maintenance_retries_same_player_then_drains_queue(scheduled, monkeypatch):
    router, _, client, logger, lines = scheduled
    kinoko, sakura = router.services.values()
    progress = SyncProgress("manual", "2026-12-15T02:00:00+08:00")
    clock = 100
    events = []
    fetch = client.fetch

    def maintenance_once():
        if len(events) == 1:
            raise SakuraMaintenanceError(900)
        return fetch()

    async def wait(stop, seconds):
        nonlocal clock
        if seconds:
            assert not router._users["first"].locked()
            if seconds == 900:
                assert datetime.fromisoformat(progress.sakura_retry_at).tzinfo == BEIJING
                assert not sakura.db.get_score_syncs("first")
                admin = AccountAdmin(router)
                for action in ("sync", "bind"):
                    with pytest.raises(AdminError, match="上游维护中") as caught:
                        await admin.perform({
                            "owner_id": "qq", "source": "sakura", "action": action,
                            "token": "s" * 48,
                        })
                    assert caught.value.status == 503
                assert not client.calls
            clock += seconds
            events.append(seconds)
        return stop.is_set()

    async def run():
        binding = await kinoko._binding("qq")
        await sakura.store.save({"first": binding, "qq": binding})
        actual = sakura.force_update

        async def track(owner, *, attempt=None):
            if attempt:
                events.append(owner)
            return await actual(owner, attempt=attempt)

        monkeypatch.setattr("service.monotonic", lambda: clock)
        monkeypatch.setattr(sakura, "force_update", track)
        monkeypatch.setattr(client, "fetch", maintenance_once)
        monkeypatch.setattr(source_service, "_wait_for_stop", wait)
        await router.sync_bound_scores(asyncio.Event(), logger, progress=progress)
        assert events == ["first", 900, "first", 10, "qq"]
        assert progress.sakura_retry_at is None and progress.retries == 1
        assert progress.processed == progress.total == 3
        logs = kinoko.db.get_auto_sync_logs()
        assert logs["runs"][0]["success"] == 3 and logs["runs"][0]["recovered"] == 1
        assert not logs["items"] and kinoko.db.get_scores("qq")
        assert len(sakura.db.get_score_syncs("first")) == 1
        assert sakura.db.get_scores("qq")
        assert "上游维护中" in str(lines) and "tk_test" not in str(lines)

    asyncio.run(run())


def test_manual_maintenance_defers_batch_without_spending_retry(scheduled, monkeypatch):
    router, _, client, logger, _ = scheduled
    kinoko, sakura = router.services.values()
    clock = 100
    waits = []

    def unavailable():
        raise SakuraMaintenanceError()

    async def wait(stop, seconds):
        nonlocal clock
        if seconds:
            waits.append(seconds)
            clock += seconds
        return False

    async def run():
        nonlocal clock
        await sakura.store.save(await kinoko.store.load())
        monkeypatch.setattr("service.monotonic", lambda: clock)
        with monkeypatch.context() as patch:
            patch.setattr(client, "fetch", unavailable)
            ok, message = await router.manage_source("qq", "sakura", "sync")
            assert not ok and "上游维护" in message
        clock += 90
        monkeypatch.setattr(source_service, "_wait_for_stop", wait)
        await router.sync_bound_scores(asyncio.Event(), logger, max_retries=0)
        assert waits == [810] and client.calls == 1
        assert sakura.db.get_auto_sync_attempts(["qq"])["qq"]["attempt"] == 1
        run = kinoko.db.get_auto_sync_logs()["runs"][0]
        assert run["success"] == 2 and run["recovered"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("retries", [0, 2])
def test_sakura_maintenance_exhaustion_preserves_scores_and_skips_others(
    scheduled, monkeypatch, retries
):
    router, _, client, logger, _ = scheduled
    kinoko, sakura = router.services.values()
    clock = 100
    calls = []

    def unavailable():
        calls.append(clock)
        raise SakuraMaintenanceError(120)

    async def wait(stop, seconds):
        nonlocal clock
        clock += seconds
        return False

    async def run():
        binding = await kinoko._binding("qq")
        await sakura.store.save(dict.fromkeys(("qq", "second", "third"), binding))
        assert (await sakura.force_update("qq"))[0]
        previous = sakura.db.get_score_syncs("qq")
        monkeypatch.setattr("service.monotonic", lambda: clock)
        monkeypatch.setattr(client, "fetch", unavailable)
        monkeypatch.setattr(source_service, "_wait_for_stop", wait)
        await router.sync_bound_scores(asyncio.Event(), logger, max_retries=retries)
        assert calls == [100 + 120 * i for i in range(retries + 1)]
        logs = kinoko.db.get_auto_sync_logs()
        run = logs["runs"][0]
        assert (run["success"], run["failed"], run["skipped"]) == (1, 1, 2)
        assert "维护" in run["sources"]["sakura"]["error"]
        assert len(logs["items"]) == 1 and "维护" in logs["items"][0]["detail"]
        assert logs["items"][0]["attempt"] == retries + 1
        assert sakura.db.get_score_syncs("qq") == previous
        assert not sakura.db.get_auto_sync_attempts(["second", "third"])

    asyncio.run(run())


def test_throttle_before_next_owner_then_retry_at_tail_without_holding_locks(scheduled, monkeypatch):
    router, client, _, logger, lines = scheduled
    service = router.services["kinoko"]
    events = []
    original = client.kinoko
    failed = False

    def throttle(*args):
        nonlocal failed
        if not failed:
            failed = True
            raise KinokoAPIError("tk_never_print", status=429, retry_after=75)
        return original(*args)

    async def wait(stop, seconds):
        if seconds:
            assert not any(lock.locked() for lock in router._users.values())
            events.append(seconds)
        return stop.is_set()

    async def run():
        binding = await service._binding("qq")
        await service.store.save({"other": binding, "qq": binding})
        real = service.force_update

        async def track(owner, *, attempt):
            events.append(owner)
            return await real(owner, attempt=attempt)

        monkeypatch.setattr(service, "force_update", track)
        monkeypatch.setattr(client, "kinoko", throttle)
        monkeypatch.setattr(source_service, "_wait_for_stop", wait)
        await router.sync_bound_scores(asyncio.Event(), logger, interval_seconds=8, rotation=1)
        assert events == ["qq", 75, "other", 30, "qq"]
        assert client.calls == 4  # No hiroba request immediately after HTTP 429.
        assert "tk_never_print" not in str(lines)
        assert any("HTTP 429" in line for line in lines)
        assert any("成功 2，部分成功 0，失败 0" in line for line in lines)
        status = (await AccountAdmin(router).account("qq"))["sources"][0]["auto_sync"]
        assert status["result"] == "success" and status["attempt"] == 2
        logs = service.db.get_auto_sync_logs()
        assert logs["runs"][0]["recovered"] == 1
        assert logs["runs"][0]["failed"] == 0 and not logs["items"]
        assert len(service.db.get_rating_sync_history("qq", "001234", "cn")["items"]) == 1

    asyncio.run(run())


def test_permanent_and_partial_outcomes_preserve_history_and_redact_detail(scheduled, monkeypatch):
    router, client, _, logger, messages = scheduled
    service = router.services["kinoko"]
    admin = AccountAdmin(router)

    def denied(*args):
        raise KinokoAPIError("tk_do_not_echo_401", status=401)

    def throttled(*args):
        raise KinokoAPIError("tk_do_not_echo_429", status=429)

    async def run():
        monkeypatch.setattr(client, "hiroba", throttled)
        await router.sync_bound_scores(asyncio.Event(), logger)
        before = (await admin.account("qq"))["sources"][0]
        assert before["auto_sync"]["result"] == "partial"
        assert before["auto_sync"]["detail"] == "hiroba HTTP 429"
        assert len(service.db.get_score_syncs("qq")) == 1
        monkeypatch.setattr(client, "kinoko", denied)
        await router.sync_bound_scores(asyncio.Event(), logger)
        inventory = await admin.users({})
        after = inventory["items"][0]["sources"][0]
        assert after == (await admin.account("qq"))["sources"][0]
        assert after["auto_sync"]["result"] == "failed"
        assert after["auto_sync"]["attempt"] == 1
        assert after["auto_sync"]["detail"] == "kinoko HTTP 401"
        assert after["last_success_at"] == before["last_success_at"] is not None
        assert service.db.get_sync_state("qq")["last_sync_ok"] == 0
        assert len((await admin.rating_history({"owner_id": "qq"}))["items"]) == 1
        assert "tk_" not in str(messages) + str(inventory)
        assert "001234" not in str(messages)
        logs = service.db.get_auto_sync_logs()
        latest, previous = logs["runs"]
        assert latest["failed"] == 1 and latest["partial"] == 0
        assert logs["items"][0]["detail"] == "kinoko HTTP 401"
        assert logs["items"][0]["attempted_at"] == after["auto_sync"]["attempted_at"]
        details = service.db.get_auto_sync_logs(previous["id"])
        assert previous["partial"] == 1 and previous["failed"] == 0
        assert details["items"][0]["detail"] == "hiroba HTTP 429"
        assert "tk_" not in str(logs) + str(details)
        service.db.reset_current_player("qq")
        assert (await admin.account("qq"))["sources"][0]["auto_sync"] is None

    asyncio.run(run())


def test_retry_limit_backoff_and_rebinding_during_wait(scheduled, monkeypatch):
    router, client, _, logger, _ = scheduled
    service = router.services["kinoko"]
    delays = []
    calls = []

    def unavailable(*args):
        calls.append(1)
        raise KinokoAPIError("service offline", status=503)

    async def wait(stop, seconds):
        if seconds:
            delays.append(seconds)
        return stop.is_set()

    async def run():
        monkeypatch.setattr(client, "kinoko", unavailable)
        monkeypatch.setattr(client, "hiroba", unavailable)
        monkeypatch.setattr(source_service, "_wait_for_stop", wait)
        await router.sync_bound_scores(asyncio.Event(), logger)
        assert delays == [30, 60, 120] and len(calls) == 8
        status = service.db.get_auto_sync_attempts(["qq"])["qq"]
        assert status["attempt"] == 4 and status["result"] == "failed"
        latest = service.db.get_auto_sync_logs()
        assert latest["runs"][0]["failed"] == 1
        assert len(latest["items"]) == 1 and latest["items"][0]["attempt"] == 4
        assert service.db.get_score_syncs("qq") == []

        async def rebind(stop, seconds):
            if seconds:
                await service.store.save({"qq": {"player_id": "new", "apikey": "changed"}})
            return False

        monkeypatch.setattr(source_service, "_wait_for_stop", rebind)
        await router.sync_bound_scores(asyncio.Event(), logger)
        assert len(calls) == 10
        latest = service.db.get_auto_sync_logs()
        assert latest["runs"][0]["skipped"] == 1 and latest["items"] == []
        assert (await AccountAdmin(router).account("qq"))["sources"][0]["auto_sync"] is None

    asyncio.run(run())


def test_full_37_owner_rotation_and_interruptible_wait(scheduled, monkeypatch):
    router, _, _, logger, _ = scheduled
    service = router.services["kinoko"]
    events = []
    paused = asyncio.Event()
    real_wait = source_service._wait_for_stop

    async def update(owner, *, attempt):
        events.append(owner)
        return True, ""

    async def wait(stop, seconds):
        if seconds:
            events.append(seconds)
        return False

    async def interruptible(stop, seconds):
        if seconds:
            paused.set()
        return await real_wait(stop, seconds)

    async def run():
        binding = await service._binding("qq")
        await service.store.save({str(i): binding for i in range(37)})
        monkeypatch.setattr(service, "force_update", update)
        monkeypatch.setattr(source_service, "_wait_for_stop", wait)
        await router.sync_bound_scores(asyncio.Event(), logger, rotation=36)
        assert events[::2] == ["36"] + [str(i) for i in range(36)]
        assert events[1::2] == [10] * 36
        events.clear()
        monkeypatch.setattr(source_service, "_wait_for_stop", interruptible)
        stop = asyncio.Event()
        task = asyncio.create_task(router.sync_bound_scores(stop, logger, interval_seconds=300))
        await asyncio.wait_for(paused.wait(), timeout=3)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
        assert events == ["0"]
        latest = service.db.get_auto_sync_logs()["runs"][0]
        assert latest["interrupted"] and latest["skipped"] == 36 and latest["success"] == 1

    asyncio.run(run())


def test_kinoko_cooldown_releases_same_owner_for_sakura(scheduled, monkeypatch):
    router, client, _, logger, _ = scheduled
    kinoko = router.services["kinoko"]
    sakura = router.services["sakura"]
    cooldown = asyncio.Event()
    sakura_done = asyncio.Event()
    actual_update = sakura.force_update

    def throttled(*args):
        raise KinokoAPIError("busy", status=429)

    async def wait(stop, seconds):
        if seconds:
            assert seconds == 60
            cooldown.set()
            await sakura_done.wait()
            stop.set()
        return stop.is_set()

    async def update(owner, *, attempt):
        result = await actual_update(owner, attempt=attempt)
        sakura_done.set()
        return result

    async def run():
        await sakura.store.save(await kinoko.store.load())
        load = sakura.store.load

        async def start_sakura_after_throttle():
            await cooldown.wait()
            return await load()

        monkeypatch.setattr(sakura.store, "load", start_sakura_after_throttle)
        monkeypatch.setattr(sakura, "force_update", update)
        monkeypatch.setattr(client, "kinoko", throttled)
        monkeypatch.setattr(source_service, "_wait_for_stop", wait)
        await asyncio.wait_for(router.sync_bound_scores(asyncio.Event(), logger), timeout=5)
        assert sakura_done.is_set() and sakura.db.get_scores("qq")
        assert not kinoko.db.get_scores("qq")
        logs = kinoko.db.get_auto_sync_logs()
        run = logs["runs"][0]
        assert run["sources"]["sakura"]["success"] == run["sources"]["kinoko"]["failed"] == 1
        assert run["interrupted"] and len(logs["items"]) == 1
        assert logs["items"][0]["source"] == "kinoko"

    asyncio.run(run())


@pytest.mark.parametrize("retries", [0, 1, 10])
def test_custom_retry_budget_is_additional_and_bounded(scheduled, monkeypatch, retries):
    router, _, _, logger, _ = scheduled
    service = router.services["kinoko"]
    delays = []

    async def fail(owner, *, attempt):
        attempt.stage = ""
        attempt.request_failed("kinoko", OSError("private address"))
        return False, "secret"

    async def wait(stop, seconds):
        delays.append(seconds)
        return False

    monkeypatch.setattr(service, "force_update", fail)
    monkeypatch.setattr(source_service, "_wait_for_stop", wait)
    asyncio.run(router.sync_bound_scores(asyncio.Event(), logger, max_retries=retries))
    assert delays == ([0, 30, 60, 120, 240] + [300] * 6)[:retries + 1]
    log = service.db.get_auto_sync_logs()
    assert log["runs"][0]["max_retries"] == retries
    assert log["items"][0]["attempt"] == 1 + retries
    assert "secret" not in str(log) and "private address" not in str(log)


def test_source_error_is_visible_and_does_not_hide_other_results(scheduled, monkeypatch):
    router, _, _, logger, messages = scheduled

    async def fail():
        raise OSError("secret")

    monkeypatch.setattr(router.services["sakura"].store, "load", fail)
    asyncio.run(router.sync_bound_scores(asyncio.Event(), logger))
    logs = router.services["kinoko"].db.get_auto_sync_logs()
    run = logs["runs"][0]
    assert run["sources"]["sakura"]["error"] and run["success"] == 1
    assert not run["failed"] and not logs["items"]
    assert "secret" not in str(logs) + str(messages)


def test_sync_logs_survive_restart_and_expire_after_30_batches(tmp_path):
    path = tmp_path / "logs.db"
    db = ScoreDatabase(path)
    try:
        for i in range(31):
            db.save_auto_sync_run({"failed": i}, [{"player_id": str(i)}])
    finally:
        db.close()
    db = ScoreDatabase(path)
    try:
        data = db.get_auto_sync_logs()
        assert len(data["runs"]) == 30 and data["items"] == [{"player_id": "30"}]
        assert db.get_auto_sync_logs(1)["selected_id"] is None
        assert db.get_auto_sync_logs(2)["items"] == [{"player_id": "1"}]
    finally:
        db.close()
