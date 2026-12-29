"""Progress ranking, template rendering and the plugin's scheduled send path."""

import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import mock_astrbot as mock
import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
mock.install()

import leaderboards as boards
import main
import service as score_service
from api_client import KinokoAPIError
from auto_sync import BEIJING, SyncSchedule
from leaderboard_image import (
    BACKGROUND,
    _drum_face,
    _portrait,
    render_progress_leaderboard,
)
from rating import RATING_ALGORITHM_VERSION
from storage import ScoreDatabase, load_charts

END = datetime(2026, 12, 7, 20, tzinfo=BEIJING)
START = END - timedelta(days=7)
CUTOFF = END + timedelta(seconds=1)
TARGET = "qq-adapter:GroupMessage:123456789"


def _snapshot(
    db, owner, player, when, rating, *, server="cn", feed="kinoko", version="test",
    algorithm=RATING_ALGORITHM_VERSION, schema=2,
):
    db.save_rating_sync(
        owner,
        feed,
        {
            "meta": {"playerId": player, "server": server},
            "summary": {"rating": rating},
            "profileSyncedAt": when.astimezone(timezone.utc).isoformat(timespec="seconds"),
        },
        (algorithm, version, schema),
    )


@pytest.mark.parametrize("period", ("day", "week", "month"))
def test_board_adds_confirmed_gains_before_and_after_formula_change(tmp_path, period):
    start, _ = boards.progress_window(period, END)
    old = "taiko-signal-rhythm-v2-r2-constant-cap-envelope-v1"
    bindings = {"qq": {"player_id": "1234"}, "duplicate": {"player_id": "1234"}}
    members = {"qq": "玩家", "duplicate": "同一账号"}

    def current():
        (entry,) = boards._rank_progress(db, bindings, members, "cn", start, CUTOFF, "cn")
        assert (entry.owner, entry.nickname, entry.player_id) == ("qq", "玩家", "1234")
        return entry

    with closing(ScoreDatabase(tmp_path / "weighted.db")) as db:
        _snapshot(db, "qq", "1234", start - timedelta(seconds=1), 10, algorithm=old)
        entry = current()
        assert (entry.end, entry.gain, entry.pending) == (10, None, "sync")
        _snapshot(db, "qq", "1234", start, 10.5, algorithm=old)
        entry = current()
        assert (entry.end, entry.gain, entry.pending) == (Decimal("10.5"), Decimal("0.5"), None)

        _snapshot(db, "duplicate", "1234", start, 11, algorithm=old)
        _snapshot(db, "qq", "1234", END - timedelta(hours=1), 9.0)
        entry = current()
        assert (entry.end, entry.gain, entry.pending) == (9, Decimal("0.5"), None)

        _snapshot(db, "qq", "1234", END, 9.00025)
        history = db.get_rating_sync_history("qq", "1234", "cn")["items"]
        assert [point["delta"] for point in history] == [0.00025, None, 0.5, None]
        entry = current()
        assert entry.ranked and (entry.start, entry.gain) == (9, Decimal("0.50025"))


def test_monday_update_keeps_last_weeks_gain_only_in_month_and_last_week(tmp_path):
    monday = datetime(2026, 12, 28, tzinfo=BEIJING)
    tuesday = monday + timedelta(days=1)
    with closing(ScoreDatabase(tmp_path / "monday.db")) as db:
        def gain(period, at, *, previous=False):
            schedule = boards.LeaderboardSchedule.from_config({
                "target": TARGET, "period": period,
                "period_mode": "previous" if previous else "current",
            })
            start, end = schedule.send_window(at)
            (row,) = boards._rank_progress(
                db, {"111": {"player_id": "123"}}, {"111": "玩家"}, "cn",
                start, min(end, at + timedelta(seconds=1)), "cn", historical=at >= end,
            )
            return row.gain

        _snapshot(db, "111", "123", monday - timedelta(days=2), 8, algorithm="old")
        _snapshot(db, "111", "123", monday - timedelta(days=1), 8.2, algorithm="old")
        _snapshot(db, "111", "123", monday, 7.8)
        _snapshot(db, "111", "123", tuesday, 7.85)

        assert gain("week", monday, previous=True) == gain("month", monday) == Decimal("0.2")
        assert gain("day", monday) is gain("week", monday) is None
        assert gain("month", tuesday) == Decimal("0.25")
        assert gain("day", tuesday) == gain("week", tuesday) == Decimal("0.05")


@pytest.mark.parametrize("period", ("day", "week", "month"))
@pytest.mark.parametrize("historical", (False, True))
def test_version_segments_do_not_bridge_reversions_or_cross_periods(tmp_path, period, historical):
    start, end = boards.progress_window(period, END)
    second = timedelta(seconds=1)
    with closing(ScoreDatabase(tmp_path / "segments.db")) as db:
        def point(at, rating, **kwargs):
            _snapshot(db, "111", "123", at, rating, **kwargs)

        # Only the last pre-period reading is a baseline. Each return to
        # an earlier catalog, schema or formula starts a separate segment.
        point(start - 2 * second, 4)
        point(start - second, 8)
        point(start, 8.2)  # +0.20
        point(start + second, 10, version="next")
        point(start + 2 * second, 9.9, version="next")  # -0.10
        point(start + 3 * second, 7, schema=3)
        point(start + 4 * second, 7.05, schema=3)  # +0.05
        point(start + 5 * second, 6)
        point(start + 6 * second, 6.04)  # +0.04
        point(start + 7 * second, 10, algorithm="temporary")
        point(start + 8 * second, 9)
        point(start + 9 * second, 9.00025)  # +0.00025
        point(end, 11)

        (entry,) = boards._rank_progress(
            db, {"111": {"player_id": "123"}}, {"111": "玩家"}, "cn",
            start, end if historical else CUTOFF, "cn", historical=historical,
        )
        assert (entry.end, entry.gain) == (Decimal("9.00025"), Decimal("0.19025"))


def test_version_progress_picks_one_feed_per_segment_and_ranks_by_total(tmp_path):
    members = {owner: owner for owner in ("111", "222", "333", "444", "555")}
    bindings = {owner: {"player_id": owner} for owner in members}
    with closing(ScoreDatabase(tmp_path / "feeds.db")) as db:
        def point(owner, offset, rating, **kwargs):
            _snapshot(db, owner, owner, START + timedelta(seconds=offset), rating, **kwargs)

        # Prefer kinoko over a larger hiroba gain, then fall back in the new segment.
        point("111", -1, 8, algorithm="old")
        point("111", 0, 6, algorithm="old", feed="hiroba")
        point("111", 1, 8.2, algorithm="old")
        point("111", 2, 7, algorithm="old", feed="hiroba")
        point("111", 3, 10, feed="hiroba")
        point("111", 4, 10.05, feed="hiroba")
        point("111", 5, 11)
        point("222", 0, 7)
        point("222", 1, 7.24)
        # Version jumps alone cannot produce a gain. Net losses stay hidden.
        point("333", 0, 5, algorithm="old")
        point("333", 1, 9)
        for owner, last in (("444", 9.2), ("555", 9.1)):
            point(owner, 0, 5, algorithm="old")
            point(owner, 1, 4.8, algorithm="old")
            point(owner, 2, 9)
            point(owner, 3, last)

        entries = boards._rank_progress(db, bindings, members, "cn", START, CUTOFF, "cn")
        assert [(row.owner, row.gain, row.pending) for row in entries] == [
            ("111", Decimal("0.25"), None), ("222", Decimal("0.24"), None),
            ("444", Decimal(0), None), ("333", None, "comparison"),
        ]
        assert entries[0].end == Decimal("10.05")


@pytest.mark.parametrize(("period", "instant", "start", "end"), [
    ("day", "2026-12-31T16:00:00+00:00", "2027-01-01", "2027-01-02"),
    ("week", "2026-12-06T23:59:59+08:00", "2026-11-30", "2026-12-07"),
    ("week", "2026-12-07T00:00:00+08:00", "2026-12-07", "2026-12-14"),
    ("week", "2027-01-01T08:30:00+08:00", "2026-12-28", "2027-01-04"),
    ("month", "2024-02-29T23:59:59+08:00", "2024-02-01", "2024-03-01"),
    ("month", "2026-12-31T23:59:59+08:00", "2026-12-01", "2027-01-01"),
    ("year", "2024-02-29T00:00:00+08:00", "2024-01-01", "2025-01-01"),
])
def test_beijing_calendar_windows(period, instant, start, end):
    assert boards.progress_window(period, datetime.fromisoformat(instant)) == tuple(
        datetime.fromisoformat(date).replace(tzinfo=BEIJING) for date in (start, end)
    )


@pytest.mark.parametrize(("period", "text", "start", "end"), [
    ("day", "2024-02-29", "2024-02-29", "2024-03-01"),
    ("day", "2024年2月29日", "2024-02-29", "2024-03-01"),
    ("day", "20240229", "2024-02-29", "2024-03-01"),
    ("day", "11-30", "2026-11-30", "2026-12-01"),
    ("day", "5", "2026-12-05", "2026-12-06"),
    ("day", "2025-02", "2025-02-07", "2025-02-08"),
    ("week", "2026 1 1", "2025-12-29", "2026-01-05"),
    ("week", "12月6日", "2026-11-30", "2026-12-07"),
    ("week", "12/07", "2026-12-07", "2026-12-14"),
    ("month", "2024-02", "2024-02-01", "2024-03-01"),
    ("month", "2024年2月29日", "2024-02-01", "2024-03-01"),
    ("month", "11", "2026-11-01", "2026-12-01"),
    ("month", "202511", "2025-11-01", "2025-12-01"),
    ("month", "2025", "2025-12-01", "2026-01-01"),
])
def test_query_dates_use_current_beijing_defaults(period, text, start, end):
    now = datetime.fromisoformat("2026-12-06T17:00:00+00:00")  # Beijing: Dec 7, 01:00
    assert boards.progress_query_window(period, text, now) == tuple(
        datetime.fromisoformat(date).replace(tzinfo=BEIJING) for date in (start, end)
    )


@pytest.mark.parametrize("text", [
    "2025-02-29", "2026-13", "2026-01-01 12:00", "12月32日", "0", "2026-12-08", "垃圾",
])
def test_invalid_or_future_days_never_fall_back_to_today(text):
    with pytest.raises(boards.ProgressDateError):
        boards.progress_query_window("day", text, END)


def test_historical_board_uses_only_snapshots_before_next_midnight(tmp_path, monkeypatch):
    db = ScoreDatabase(tmp_path / "scores.db")
    start = datetime(2026, 11, 1, tzinfo=BEIJING)
    end = datetime(2026, 12, 1, tzinfo=BEIJING)
    second = timedelta(seconds=1)

    async def load():
        return {"111": {"player_id": "123"}}

    async def members(context, schedule):
        return {"111": "玩家"}

    async def avatars(entries):
        assert [(e.start, e.end, e.gain) for e in entries] == [(6, 8, 2)]
        return {}

    monkeypatch.setattr(boards, "_group_members", members)
    monkeypatch.setattr(boards, "_load_avatars", avatars)
    service = SimpleNamespace(store=SimpleNamespace(load=load), db=db, default_server="cn")
    publisher = boards.LeaderboardPublisher(None, service, tmp_path, None)
    plan = boards.LeaderboardSchedule.from_config({"target": TARGET, "period": "month"})
    try:
        for at, rt in ((start - second, 6), (start, 7), (end - second, 8), (end, 9), (END, 10)):
            _snapshot(db, "111", "123", at, rt)
        # The old board remains readable after the live algorithm changes.
        monkeypatch.setattr(boards, "RATING_ALGORITHM_VERSION", "next")
        window = boards.progress_query_window("month", "2026-11-10", END)
        (png,) = asyncio.run(publisher._render(plan, END, window))
        assert png.startswith(b"\x89PNG")
    finally:
        db.close()


def test_annual_history_survives_restart_and_midnight_is_counted_once(tmp_path):
    path = tmp_path / "scores.db"
    db = ScoreDatabase(path)
    start, end = boards.progress_window("year", END)
    second = timedelta(seconds=1)
    try:
        for at, rt in (
            (start - second, 5), (start, 6), (END, 7), (end - second, 8), (end, 9),
        ):
            _snapshot(db, "111", "123", at, rt)
        db.vacuum()
    finally:
        db.close()

    db = ScoreDatabase(path)
    try:
        def gain(period, at):
            (row,) = boards._rank_progress(
                db, {"111": {"player_id": "123"}}, {"111": "玩家"}, "cn",
                *boards.progress_window(period, at), "cn",
            )
            return row.gain

        assert gain("year", END) == 3
        assert gain("day", start) == 1
        assert gain("month", END) == 2
        assert gain("day", end - second) == 1
        assert gain("year", end) == gain("day", end) == 1
        assert len(db.get_rating_sync_history("111", "123", "cn")["items"]) == 5
    finally:
        db.close()


def test_only_public_periods_are_selectable(tmp_path):
    assert boards.default_progress_period({"leaderboard_progress_days": 30}) == "month"
    with pytest.raises(ValueError):
        boards.LeaderboardSchedule.from_config({"target": TARGET, "period": "year"})
    publisher = boards.LeaderboardPublisher(None, None, tmp_path, None)
    with pytest.raises(ValueError):
        asyncio.run(publisher.preview({}, "qq", "12345", "year"))


def test_rank_uses_window_identity_and_comparable_snapshots(tmp_path):
    db = ScoreDatabase(tmp_path / "scores.db")
    try:
        members, bindings = {}, {}
        for number in range(1, 25):
            owner, player = str(10000 + number), f"31{number:06d}"
            members[owner] = f"玩家 {number}"
            bindings[owner] = {"player_id": player, "server": "cn"}
            _snapshot(db, owner, player, START - timedelta(days=2), 6.9)
            _snapshot(db, owner, player, START - timedelta(seconds=1), 7)
            _snapshot(db, owner, player, END - timedelta(hours=1), 7 + number / 100)
            _snapshot(db, owner, player, END + timedelta(seconds=1), 10)

        # Keep the better result when two QQ members bind the same game ID.
        duplicate = "20001"
        members[duplicate] = "重复玩家"
        bindings[duplicate] = bindings["10024"]
        _snapshot(db, duplicate, "31000024", START, 7)
        _snapshot(db, duplicate, "31000024", END, 7.1)

        newcomer = "20002"
        members[newcomer] = "新玩家"
        bindings[newcomer] = {"player_id": "00000002", "server": "cn"}
        _snapshot(
            db, newcomer, "00000002", START - timedelta(hours=1), 4, version="old"
        )
        _snapshot(db, newcomer, "00000002", START + timedelta(days=1), 8, feed="kinoko")
        _snapshot(db, newcomer, "00000002", END, 8.3, feed="kinoko")
        _snapshot(db, newcomer, "00000002", END, 11, server="jp")
        _snapshot(db, newcomer, "90000002", END, 11)

        switched = "20003"
        members[switched] = "数据源切换"
        bindings[switched] = {"player_id": "00000003", "server": "cn"}
        _snapshot(db, switched, "00000003", START, 3, feed="hiroba")
        _snapshot(db, switched, "00000003", END, 9, feed="kinoko")

        no_member = "20004"
        bindings[no_member] = {"player_id": "00000004", "server": "cn"}
        _snapshot(db, no_member, "00000004", START, 1)
        _snapshot(db, no_member, "00000004", END, 10)

        entries = boards._rank_progress(db, bindings, members, "cn", START, CUTOFF, "cn")
        ranked = [entry for entry in entries if entry.ranked]
        assert len(ranked) == 20
        assert ranked[0].player_id == "00000002"
        assert (ranked[0].start, ranked[0].gain) == (Decimal(8), Decimal("0.30"))
        assert (ranked[1].owner, ranked[1].gain) == ("10024", Decimal("0.24"))
        assert all(
            entry.owner not in {duplicate, switched, no_member} for entry in ranked
        )
        assert ranked[-1].player_id == "31000006"
        assert [(entry.owner, entry.end, entry.pending) for entry in entries[20:]] == [
            (switched, 9, "comparison")
        ]
    finally:
        db.close()


def test_zero_gain_and_newcomers_do_not_take_ranks(tmp_path):
    db = ScoreDatabase(tmp_path / "scores.db")
    members, bindings = {}, {}

    def player(owner, points, player_id=None):
        members[owner] = owner
        bindings[owner] = {"player_id": player_id or owner, "server": "cn"}
        for when, rating in points:
            _snapshot(db, owner, player_id or owner, when, rating, feed="kinoko")

    try:
        for i in range(21):
            player(str(100 + i), [(START, 7), (END, 8)])
        player("201", [(START, 9), (END, 9)])
        player("202", [(END, 10)])
        player("203", [(START - timedelta(days=2), 6)])
        player("204", [(START - timedelta(days=1), 5), (START - timedelta(seconds=1), 7)])
        player("205", [(START, 8), (END, 7)])
        player("206", [(END, 12)], player_id="201")
        player("207", [(START, 7), (END, 7.001)])
        player("208", [])
        player("209", [(END, 99)])
        rows = boards._rank_progress(db, bindings, members, "cn", START, CUTOFF, "cn")
        assert len(rows) == 24
        assert all(entry.ranked for entry in rows[:20])
        # A gain of 0.001 is positive but falls below the twenty larger gains.
        assert "207" not in {entry.owner for entry in rows}
        assert {entry.owner for entry in rows[20:-1]} == {"201", "203", "204"}
        assert all(not entry.ranked and entry.gain == 0 for entry in rows[20:-1])
        assert rows[-1].owner == "202" and rows[-1].gain is None
        assert rows[-1].end == 10 and not rows[-1].ranked
    finally:
        db.close()


def test_only_a_second_comparable_rating_can_make_a_newcomers_gain_zero(tmp_path):
    db = ScoreDatabase(tmp_path / "scores.db")
    first = START + timedelta(days=1)

    def sync(when, source="kinoko", player="123", server="cn"):
        db.replace_scores(
            "111", source, [{"id": 1, "level": 4}],
            when.astimezone(timezone.utc).isoformat(timespec="seconds"),
            player, server,
        )

    def current():
        (entry,) = boards._rank_progress(
            db, {"111": {"player_id": "123"}}, {"111": "玩家"}, "cn", START, CUTOFF, "cn"
        )
        return entry

    try:
        _snapshot(db, "111", "123", first, 8.32, feed="kinoko")
        sync(first)
        sync(first, "hiroba")
        sync(END, player="456")
        sync(END, server="jp")
        sync(END + timedelta(seconds=1))
        assert current().gain is None
        sync(END)
        assert current().gain is None
        _snapshot(db, "111", "123", END, 8.32, feed="kinoko")
        assert current().gain == 0
    finally:
        db.close()


@pytest.mark.parametrize("period", ("day", "week", "month"))
def test_current_and_historical_boards_keep_primary_progress_through_fallback(
    tmp_path, monkeypatch, period
):
    start, end = boards.progress_window(period, END)
    second = timedelta(seconds=1)
    bindings = {"111": {"player_id": "123"}}
    observations = []

    class Clock(datetime):
        at = start + 2 * second

        @classmethod
        def now(cls, tz):
            return cls.at.astimezone(tz)

    async def load_bindings():
        return bindings

    async def load_members(_context, _schedule):
        return {"111": "玩家"}

    async def load_avatars(_entries):
        return {}

    def render(entries, _avatars, window_start, window_end, output, **_kwargs):
        assert (window_start, window_end) == (start, end)
        observations.append([(entry.start, entry.end, entry.gain) for entry in entries])
        output.write(b"leaderboard")

    monkeypatch.setattr(boards, "datetime", Clock)
    monkeypatch.setattr(boards, "_group_members", load_members)
    monkeypatch.setattr(boards, "_load_avatars", load_avatars)
    monkeypatch.setitem(boards.RENDERERS, "progress", render)

    with closing(ScoreDatabase(tmp_path / "scores.db")) as db:
        service = SimpleNamespace(
            store=SimpleNamespace(load=load_bindings), db=db, default_server="cn",
        )
        publisher = boards.LeaderboardPublisher(None, service, tmp_path, None)
        _snapshot(db, "111", "123", start - 2 * second, 8)
        _snapshot(db, "111", "123", start - second, 8.9, feed="hiroba")
        _snapshot(db, "111", "123", start, 8.3)
        _snapshot(db, "111", "123", start + second, 9, feed="hiroba")
        _snapshot(db, "111", "123", start + 2 * second, 9.2, feed="hiroba")
        _snapshot(db, "111", "123", start + 3 * second, 8.6)
        _snapshot(db, "111", "123", end, 11)

        async def query(date=""):
            assert await publisher.preview({}, "qq", "123456789", period, date) == [b"leaderboard"]

        asyncio.run(query())
        Clock.at = start + 3 * second
        asyncio.run(query())
        Clock.at = end
        asyncio.run(query(start.date().isoformat()))
        assert observations == [
            [(Decimal(8), Decimal("8.3"), Decimal("0.30"))],
            [(Decimal(8), Decimal("8.6"), Decimal("0.60"))],
            [(Decimal(8), Decimal("8.6"), Decimal("0.60"))],
        ]


def test_legacy_snapshots_require_known_and_matching_feeds_to_rank(tmp_path):
    path = tmp_path / "legacy.db"
    start, end = boards.progress_window("day", END)
    hour = timedelta(hours=1)
    with closing(sqlite3.connect(path)) as legacy, legacy:
        legacy.execute("""
            CREATE TABLE rating_snapshots (
                id INTEGER PRIMARY KEY, owner_id TEXT, game_player_id TEXT, server TEXT,
                captured_at TEXT, trigger TEXT, payload_json TEXT
            )
        """)
        for owner, when, rating, feed in (
            ("111", start - hour, 8, None),
            ("111", start, 9, None),
            ("222", start - hour, 7, "kinoko"),
            ("222", start, 7.3, "kinoko"),
            ("333", start - hour, 8, "hiroba"),
            ("333", start, 8.2, "hiroba"),
        ):
            payload = {
                "summary": {"rating": rating},
                "algorithmVersion": RATING_ALGORITHM_VERSION,
                "catalogVersion": "test",
                "catalogSchemaVersion": 2,
            }
            if feed is not None:
                payload["scoreSource"] = feed
            legacy.execute(
                "INSERT INTO rating_snapshots VALUES (NULL, ?, ?, 'cn', ?, 'sync', ?)",
                (owner, owner, when.astimezone(timezone.utc).isoformat(), json.dumps(payload)),
            )

    members = {owner: owner for owner in ("111", "222", "333")}
    bindings = {owner: {"player_id": owner} for owner in members}
    with closing(ScoreDatabase(path)) as db:
        entries = boards._rank_progress(db, bindings, members, "cn", start, end, "cn")
        unknown = next(entry for entry in entries if entry.owner == "111")
        assert (unknown.end, unknown.gain, unknown.pending) == (9, None, "sync")
        _snapshot(db, "111", "111", start + hour, 9.5)
        _snapshot(db, "333", "333", start + hour, 10)
        entries = boards._rank_progress(db, bindings, members, "cn", start, end, "cn", historical=True)
        assert [(entry.owner, entry.gain, entry.pending) for entry in entries] == [
            ("222", Decimal("0.30"), None), ("333", Decimal("0.20"), None),
            ("111", None, "comparison"),
        ]

        _snapshot(db, "111", "111", start + 2 * hour, 9.9)
        entries = boards._rank_progress(db, bindings, members, "cn", start, end, "cn", historical=True)
        assert [(entry.owner, entry.gain) for entry in entries] == [
            ("111", Decimal("0.40")), ("222", Decimal("0.30")), ("333", Decimal("0.20")),
        ]


def test_unversioned_reading_during_period_keeps_confirmed_progress_when_available(tmp_path):
    hour = timedelta(hours=1)
    with closing(ScoreDatabase(tmp_path / "legacy.db")) as db:
        def current():
            (entry,) = boards._rank_progress(
                db, {"111": {"player_id": "123"}}, {"111": "玩家"}, "cn", START, CUTOFF, "cn"
            )
            return entry

        _snapshot(db, "111", "123", START - hour, 8)
        _snapshot(db, "111", "123", START, 10, algorithm="")
        entry = current()
        assert (entry.end, entry.gain, entry.pending) == (10, None, "sync")

        _snapshot(db, "111", "123", START + hour, 8.3)
        _snapshot(db, "111", "123", END, 11, algorithm="")
        entry = current()
        assert (entry.end, entry.gain) == (Decimal("8.3"), Decimal("0.30"))


@pytest.fixture
def sync_player(tmp_path, monkeypatch):
    charts = load_charts(Path(main.__file__).parent / "resource" / "charts.v1.json.gz")
    (song, _), chart = next(
        (key, value) for key, value in charts.items()
        if key[1] == 4 and value.get("totalNotes", 0) >= 300
    )
    notes = chart["totalNotes"]
    store = score_service.MemoryBindingsStore({
        "111": {"apikey": "offline", "player_id": "123", "server": "cn"},
    })

    class Client:
        level = 4
        ok = 60

        def kinoko(self, *_args):
            row = {
                "song_no": song,
                "level": self.level,
                "good_cnt": notes - self.ok,
                "ok_cnt": self.ok,
                "ng_cnt": 0,
                "high_score": 1_000_000 - 1_000 * self.ok,
            }
            played = {"userid": "123", "server": "cn", "scoreInfo": [row]}
            return {"data": {"playedRecords": played}}

        def hiroba(self, *_args):
            raise KinokoAPIError("offline fixture")

    class Clock(datetime):
        at = END

        @classmethod
        def now(cls, tz):
            return cls.at.astimezone(tz)

    def sync(at, *, fetched_at=None):
        Clock.at = at
        timestamp = at.astimezone(timezone.utc).isoformat()
        fetched = (fetched_at or at).astimezone(timezone.utc).isoformat()
        replace_scores = db.replace_scores

        def store_scores(owner, source, rows, **options):
            return replace_scores(owner, source, rows, fetched_at=fetched, **options)

        with monkeypatch.context() as scope:
            scope.setattr("storage.now_iso", lambda: timestamp)
            scope.setattr(db, "replace_scores", store_scores)
            return asyncio.run(service.force_update("111"))

    def day(at, *, historical=False):
        start, end = boards.progress_window("day", at)
        return boards._rank_progress(
            db, {"111": {"player_id": "123"}}, {"111": "玩家"}, "cn",
            start, end, "cn", historical=historical,
        )

    monkeypatch.setattr(score_service, "datetime", Clock)
    client = Client()
    with closing(ScoreDatabase(tmp_path / "scores.db")) as db:
        service = score_service.ScoreService(store, lambda _: client, charts, db)
        yield db, client, sync, day


@pytest.mark.parametrize("crosses_midnight", (False, True))
def test_first_rating_and_unchanged_resync_follow_rated_observations(sync_player, crosses_midnight):
    db, client, sync, day = sync_player
    start, _ = boards.progress_window("day", END)
    second = timedelta(seconds=1)
    if not crosses_midnight:
        client.level = 3
        assert sync(start)[0]
        assert not day(start)

    client.level = 4
    fetched_at = start - second if crosses_midnight else start + second
    assert sync(start + second, fetched_at=fetched_at)[0]
    assert day(start)[0].gain is None
    assert sync(start + 2 * second)[0]
    assert day(start)[0].gain == 0
    assert len(db.get_rating_snapshots("111")) == 1


def test_failed_detailed_snapshot_does_not_move_gain_to_retry_day(sync_player, monkeypatch):
    db, client, sync, day = sync_player
    start, end = boards.progress_window("day", END)
    second = timedelta(seconds=1)
    assert sync(start - second)[0]
    client.ok = 4

    def fail_snapshot(*_args, **_kwargs):
        raise sqlite3.OperationalError("simulated detailed history failure")

    with monkeypatch.context() as scope:
        scope.setattr(db, "add_rating_snapshot", fail_snapshot)
        assert sync(end - second)[0]

    assert len(db.get_rating_snapshots("111")) == 1
    (entry,) = day(start)
    assert entry.gain > 0
    assert entry.end == Decimal(str(db.get_rating_cache("111")["summary"]["rating"]))
    assert sync(end + second)[0]
    assert day(start, historical=True) == [entry]
    assert day(end)[0].gain == 0


def test_failed_rating_transaction_reports_failure_and_retries_cleanly(sync_player):
    db, client, sync, day = sync_player
    start, _ = boards.progress_window("day", END)
    second = timedelta(seconds=1)
    assert sync(start - second)[0]
    old_rating = db.get_rating_cache("111")
    client.ok = 4
    with db.transaction() as connection:
        connection.execute("""
            CREATE TRIGGER fail_rating_sync BEFORE INSERT ON rating_sync_history
            BEGIN SELECT RAISE(ABORT, 'simulated rating history failure'); END
        """)
    ok, message = sync(start)
    assert not ok and "保存失败" in message
    assert db.get_rating_cache("111") == old_rating
    assert day(start)[0].gain == 0
    with db.transaction() as connection:
        connection.execute("DROP TRIGGER fail_rating_sync")
    assert sync(start + second)[0]
    assert day(start)[0].gain > 0
    assert len(db.get_rating_sync_history("111", "123", "cn")["items"]) == 2


def test_missing_or_unreadable_portraits_use_stable_random_drums():
    missing = _portrait(None, "123", 36).tobytes()
    assert _portrait(b"broken", "123", 36).tobytes() == missing
    for size in [(32, 32), (2001, 2000)]:
        data = BytesIO()
        Image.new("RGBA", size).save(data, "PNG")
        assert _portrait(data.getvalue(), "123", 36).tobytes() == missing
    designs = {
        _drum_face(i).resize((36, 36), Image.Resampling.LANCZOS).tobytes()
        for i in range(14)
    }
    selected = {_portrait(None, str(i), 36).tobytes() for i in range(40)}
    assert missing in designs and selected <= designs and len(selected) > 1


def test_template_is_4_by_5_and_crops_avatars_as_circles(tmp_path):
    portrait = BytesIO()
    Image.new("RGB", (90, 40), "#f02845").save(portrait, "PNG")
    entries = [
        boards.ProgressEntry(
            str(i), f"31{i:06d}", "很长的玩家昵称" * 6, Decimal("10.5"), Decimal(11)
        )
        for i in range(1, 22)
    ]
    path = tmp_path / "full.png"
    render_progress_leaderboard(
        entries, {"4": portrait.getvalue()}, *boards.progress_window("week", END),
        path, period="week", as_of=END,
    )
    with Image.open(path) as result:
        assert result.format == "PNG"
        assert result.size == (1120, 1400)
        assert result.getpixel((207, 608)) == (240, 40, 69)
        assert result.getpixel((190, 591)) == result.getpixel((172, 591))


@pytest.mark.parametrize("gainers", [1, 2, 3])
def test_first_page_podium_only_awards_confirmed_gains(gainers, monkeypatch):
    entries = [
        boards.ProgressEntry(
            str(i), str(10000 + i), f"鼓手{i}", Decimal(8),
            Decimal("8.00025") if i <= gainers else Decimal(8),
        )
        for i in range(1, 4)
    ]
    labels = {}
    original = ImageDraw.ImageDraw.text

    def record(self, xy, text, *args, **kwargs):
        labels[xy] = text
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)
    render_progress_leaderboard(
        entries, {}, *boards.progress_window("day", END), BytesIO(), period="day", as_of=END,
    )
    seats = ((561, 343, 480), (258, 343, 488), (857, 347, 495))
    for rank, (x, name_y, rank_y) in enumerate(seats, 1):
        assert labels[x, rank_y] == str(rank)
        assert labels[x, name_y] == (f"鼓手{rank}" if rank <= gainers else "空缺")


def test_unranked_board_keeps_first_page_podium_with_failed_avatars(tmp_path, monkeypatch):
    entries = [
        boards.ProgressEntry(str(i), str(10000 + i), f"鼓手{i}", Decimal(8), Decimal(8))
        for i in range(20)
    ]
    entries.append(boards.ProgressEntry("21", "10021", "新人", None, Decimal("7.19")))
    entries.append(boards.ProgressEntry("22", "10022", "旧算法玩家", None, Decimal("9.53"), "sync"))
    entries.append(boards.ProgressEntry("23", "10023", "升级后已同步", None, Decimal("8.35"), "comparison"))
    labels = []
    original = ImageDraw.ImageDraw.text

    def record(self, xy, text, *args, **kwargs):
        labels.append(text)
        return original(self, xy, text, *args, **kwargs)

    async def avatar(session, owner):
        if owner == "0":
            raise OSError("offline")
        return b"not an image"

    async def members(context, schedule):
        return {}

    async def load():
        return {}

    class Chain:
        def __init__(self):
            self.paths = []

        def file_image(self, path):
            self.paths.append(Path(path))
            return self

    delivered = []

    async def send(origin, chain):
        assert origin == TARGET and len(chain.paths) == 2
        delivered.extend(path.read_bytes() for path in chain.paths)
        return True

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)
    monkeypatch.setattr(boards, "_group_members", members)
    monkeypatch.setattr(boards, "_rank_progress", lambda *args, **kwargs: entries)
    monkeypatch.setattr(boards, "_avatar_bytes", avatar)
    monkeypatch.setattr(sys.modules["astrbot.api.event"], "MessageChain", Chain, raising=False)
    service = SimpleNamespace(store=SimpleNamespace(load=load), db=None, default_server="cn")
    publisher = boards.LeaderboardPublisher(SimpleNamespace(send_message=send), service, tmp_path, None)
    schedule = boards.LeaderboardSchedule.from_config({"target": TARGET})

    async def run():
        preview = await publisher._render(schedule, END, boards.progress_window("month", END))
        assert len(preview) == 2
        assert labels.count("RT 进步月榜") == 2
        assert any("2026.12.01 00:00 – 2027.01.01 00:00" in label for label in labels)
        assert any("截至 12.07 20:00" in label for label in labels)
        assert labels.count("+0.00") == 20
        assert labels.count("—") == 24
        assert all(labels.count(rank) == 1 for rank in ("1", "2", "3"))
        assert labels.count("本期暂无可确认的涨分") == 1
        assert "04" not in labels
        with (
            Image.open(BytesIO(preview[0])) as first,
            Image.open(BytesIO(preview[1])) as second,
            Image.open(BACKGROUND) as template,
        ):
            # The gold, silver and bronze steps are part of the background artwork.
            steps = (110, 422, 1010, 462)
            assert first.crop(steps).tobytes() == template.crop(steps).tobytes()
            assert second.getpixel((50, 158)) == template.getpixel((50, 548))
        assert "新加入" in labels and "7.19" in labels
        assert {"旧算法玩家", "10022", "上次 9.53", "待同步"} <= set(labels)
        assert {"升级后已同步", "10023", "8.35", "待比较"} <= set(labels)
        assert labels.count("1 人") == 1
        assert any("1 / 2" in label for label in labels)
        assert any("2 / 2" in label for label in labels)
        await publisher._publish(schedule, END)
        assert delivered == preview
        labels.clear()
        await publisher._render(schedule, END, boards.progress_query_window("month", "11", END))
        assert "期末 RT" in labels and "当前 RT" not in labels
        assert labels.count("缺少可比记录") == 2
        assert any("历史榜" in label and "2026.12.01 00:00" in label for label in labels)
        assert not any("截至" in label for label in labels)
        assert not list(tmp_path.glob("leaderboard-*"))

    asyncio.run(run())


@pytest.mark.parametrize(("period", "when", "start", "end"), [
    ("day", "2026-12-31T16:00:00+00:00", "2026-12-31", "2027-01-01"),
    ("week", "2026-12-07T20:00:00+08:00", "2026-11-30", "2026-12-07"),
    ("week", "2027-01-08T12:30:00+08:00", "2026-12-28", "2027-01-04"),
    ("month", "2024-03-31T14:00:00+08:00", "2024-02-01", "2024-03-01"),
    ("month", "2027-01-01T00:00:00+08:00", "2026-12-01", "2027-01-01"),
])
def test_scheduled_period_follows_board_not_frequency(period, when, start, end):
    at = datetime.fromisoformat(when)
    config = {"target": TARGET, "frequency": "daily", "period": period}
    current = boards.LeaderboardSchedule.from_config(config)
    previous = boards.LeaderboardSchedule.from_config(config | {"period_mode": "previous"})
    assert current.period_mode == "current"
    assert current.send_window(at) == boards.progress_window(period, at)
    assert previous.send_window(at) == tuple(
        datetime.fromisoformat(date).replace(tzinfo=BEIJING) for date in (start, end)
    )


@pytest.mark.parametrize("target", [TARGET, "123456789"])
@pytest.mark.parametrize("mode", ["current", "previous"])
def test_configured_schedule_sends_png_and_cleans_up(tmp_path, monkeypatch, target, mode):
    schema = json.loads(
        (Path(main.__file__).parent / "_conf_schema.json").read_text(encoding="utf-8")
    )
    fields = schema["leaderboard_schedules"]["templates"]["progress"]["items"]
    template = {key: value["default"] for key, value in fields.items()}
    assert template["period_mode"] == "current"
    plan = {**template, "__template_key": "progress", "enabled": True, "target": target}
    plan.update(period="week", period_mode=mode)
    assert boards.LeaderboardSchedule.from_config(plan).origin == target

    class MessageChain:
        def file_image(self, path):
            self.image = Path(path)
            return self

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return END.astimezone(tz)

    async def run():
        sent = asyncio.Event()
        delivered = []

        async def group_members(action, **kwargs):
            assert (action, kwargs) == (
                "get_group_member_list",
                {"group_id": 123456789},
            )
            return [{"user_id": 12345, "card": "群内玩家"}]

        async def send_message(origin, chain):
            assert origin == TARGET
            with Image.open(chain.image) as image:
                assert image.format == "PNG"
                assert image.size[0] == 1120
            delivered.append(chain.image)
            sent.set()
            return True

        async def load_avatars(entries):
            assert [(entry.nickname, entry.player_id) for entry in entries] == [
                ("群内玩家", "00001234")
            ]
            assert entries[0].gain == (2 if mode == "previous" else 1)
            return {}

        adapter = SimpleNamespace(
            meta=lambda: SimpleNamespace(name="aiocqhttp", id="qq-adapter"),
            get_client=lambda: SimpleNamespace(call_action=group_members),
        )
        context = mock.Context()
        context.platform_manager = SimpleNamespace(get_insts=lambda: [adapter])
        context.get_platform_inst = lambda instance: (
            adapter if instance == "qq-adapter" else None
        )
        context.send_message = send_message
        monkeypatch.setattr(
            sys.modules["astrbot.api.event"],
            "MessageChain",
            MessageChain,
            raising=False,
        )
        monkeypatch.setattr(main.StarTools, "get_data_dir", lambda _name: str(tmp_path))
        monkeypatch.setattr(boards, "datetime", Clock)
        monkeypatch.setattr(boards, "_load_avatars", load_avatars)
        monkeypatch.setattr(
            SyncSchedule,
            "next_run",
            lambda self, after: END if not sent.is_set() else END + timedelta(days=7),
        )

        config = {
            "chart_library_auto_install": False,
            "leaderboard_schedules": [plan, plan],
        }
        plugin = main.RTLinkPlugin(context, config)
        try:
            await plugin.service.services["kinoko"].store.save(
                {
                    "12345": {
                        "apikey": "tk_synthetic",
                        "player_id": "00001234",
                        "server": "cn",
                    }
                }
            )
            monday = END.replace(hour=0)
            _snapshot(plugin.db, "12345", "00001234", monday - timedelta(days=8), 5.5)
            _snapshot(plugin.db, "12345", "00001234", monday - timedelta(seconds=1), 7.5)
            _snapshot(plugin.db, "12345", "00001234", monday, 8)
            _snapshot(plugin.db, "12345", "00001234", END, 8.5)
            _snapshot(plugin.db, "12345", "00001234", CUTOFF, 9.5)
            await plugin.initialize()
            task = plugin.leaderboards._task
            await plugin.initialize()
            assert plugin.leaderboards._task is task
            await asyncio.wait_for(sent.wait(), timeout=5)
        finally:
            await plugin.terminate()
        assert len(delivered) == 1
        assert not delivered[0].exists()

    asyncio.run(run())


def test_whitelist_isolates_failures_and_resolves_once_per_batch(tmp_path, monkeypatch):
    async def run():
        lookups, sent, warnings = [], [], []

        async def group_list(adapters):
            lookups.append(adapters)
            return {
                ("qq-adapter", "123456789"): "甲",
                ("other", "222"): "乙",
                ("other", "333"): "丙",
                ("qq-adapter", "333"): "丙",
                ("other", "444"): "未选择",
            }, True

        async def publish(schedule, end):
            sent.append((schedule.origin, schedule.period, end))
            if schedule.origin == TARGET:
                raise RuntimeError("send failed")

        publisher = boards.LeaderboardPublisher(
            None, None, tmp_path, SimpleNamespace(warning=warnings.append)
        )
        monkeypatch.setattr(boards, "_group_list", group_list)
        monkeypatch.setattr(publisher, "_publish", publish)
        plan = {"enabled": True, "target": "123456789 333 222 222", "days": 30}
        config = {"leaderboard_schedules": [
            plan, plan | {"target": TARGET}, plan | {"target": "444", "enabled": False}
        ]}
        schedules = publisher._configured_schedules(config)
        await publisher._publish_batch(schedules, END)
        assert len(lookups) == 1 and len(warnings) == 2
        assert sent == [(TARGET, "month", END), ("other:GroupMessage:222", "month", END)]
        publisher._stop.set()
        await publisher._publish_batch(schedules, END)
        assert len(sent) == 2

    asyncio.run(run())


def test_bare_group_requires_a_unique_platform():
    def adapter(platform, groups):
        async def call(action, **params):
            assert action == "get_group_list"
            return groups

        return SimpleNamespace(
            meta=lambda: SimpleNamespace(name="aiocqhttp", id=platform),
            get_client=lambda: SimpleNamespace(call_action=call),
        )

    async def run():
        group = [{"group_id": "123456789", "group_name": "群名"}]
        adapters = [adapter("qq-adapter", group), adapter("other", [])]
        context = SimpleNamespace(platform_manager=SimpleNamespace(get_insts=lambda: adapters))
        schedule = boards.LeaderboardSchedule.from_config({"target": "123456789"})
        assert (await boards._resolve_target(context, schedule)).origin == TARGET
        for rows in (group, None):
            adapters[1] = adapter("other", rows)
            with pytest.raises(ValueError, match="发送平台"):
                await boards._resolve_target(context, schedule)
        explicit = boards.LeaderboardSchedule.from_config({"target": TARGET})
        assert await boards._resolve_target(context, explicit) == explicit

    asyncio.run(run())


def test_group_command_renders_only_here_even_when_paused(tmp_path, monkeypatch):
    async def run():
        calls = []

        async def members(action, **params):
            calls.append((action, params))
            return []

        adapter = SimpleNamespace(
            meta=lambda: SimpleNamespace(name="aiocqhttp", id="qq-adapter"),
            get_client=lambda: SimpleNamespace(call_action=members),
        )
        context = mock.Context()
        context.get_platform_inst = lambda name: adapter if name == "qq-adapter" else None
        monkeypatch.setattr(main.StarTools, "get_data_dir", lambda _name: str(tmp_path))
        monkeypatch.setitem(sys.modules, "astrbot.api.message_components",
                            SimpleNamespace(Image=SimpleNamespace(fromBytes=bytes)))
        config = {
            "chart_library_auto_install": False,
            "leaderboard_enabled": False,
            "leaderboard_schedules": [
                {"target": "other:GroupMessage:123456789", "days": 2, "enabled": True},
                {"target": "111 123456789", "period": "day", "period_mode": "previous",
                 "server": "jp", "enabled": True},
            ],
        }
        plugin = main.RTLinkPlugin(context, config)
        ranked = []

        def rank(db, bindings, members, server, start, end, default, *, historical):
            assert historical == (end <= now)
            ranked.append((server, start, end))
            return []

        now = datetime(2026, 12, 9, 12, 34, 56, 789, tzinfo=BEIJING)

        class Clock(datetime):
            @classmethod
            def now(cls, tz):
                return now.astimezone(tz)

        monkeypatch.setattr(boards, "datetime", Clock)
        monkeypatch.setattr(boards, "_rank_progress", rank)

        async def command(name, group="123456789"):
            event = mock.AstrMessageEvent("123", not group, False, "/rtlink " + name, group_id=group)
            event.chain_result = lambda chain: chain[0]
            return [reply async for reply in plugin.rtlink(event)]

        try:
            await plugin.initialize()
            assert "群内" in (await command("进步榜", ""))[0]
            assert "用法" in (await command("进步榜 88888"))[0]
            assert "未知子指令" in (await command("进步年榜"))[0]
            assert "用法" in (await command("进步周榜 88888"))[0]
            assert "尚未开始" in (await command("进步月榜 2027-01"))[0]
            assert "日期无效" in (await command("进步日榜 2025-02-29"))[0]
            assert "日期无效" in (await command("进步日榜 20260229"))[0]
            assert not calls
            for name, group, default, first_day in (
                ("进步榜", "123456789", "week", 7),
                ("RT 进步榜", "98765", "day", 9),
                ("RT进步榜", "98765", "year", 1),
                ("进步日榜", "123456789", "month", 9),
                ("进步周榜", "123456789", "day", 7),
                ("进步月榜", "123456789", "week", 1),
                ("进步周榜 2026-12-07", "123456789", "day", 7),
                ("进步月榜 2026-12-01", "123456789", "week", 1),
                ("进步周榜 20261208", "123456789", "day", 7),
                ("进步月榜 20261208", "123456789", "week", 1),
            ):
                config["leaderboard_progress_period"] = default
                (png,) = await command(name, group)
                with Image.open(BytesIO(png)) as image:
                    assert image.format == "PNG" and image.size == (1120, 626)
                assert calls[-1] == ("get_group_member_list", {"group_id": int(group)})
                assert ranked[-1] == (
                    "jp" if group == "123456789" else "cn",
                    datetime(2026, 12, first_day, tzinfo=BEIJING),
                    datetime(2026, 12, 9, 12, 34, 57, tzinfo=BEIJING),
                )
                assert config["leaderboard_progress_period"] == default
            config["leaderboard_progress_period"] = "month"
            for query, start, end in (
                ("进步日榜 12-06", "2026-12-06", "2026-12-07"),
                ("进步日榜 20261208", "2026-12-08", "2026-12-09"),
                ("进步周榜 2026年1月1日", "2025-12-29", "2026-01-05"),
                ("进步月榜 2024-02", "2024-02-01", "2024-03-01"),
                ("进步榜 11", "2026-11-01", "2026-12-01"),
                ("RT 进步榜 2025-12", "2025-12-01", "2026-01-01"),
                ("RT进步榜 ２０２６０１", "2026-01-01", "2026-02-01"),
            ):
                (png,) = await command(query)
                assert png.startswith(b"\x89PNG")
                assert ranked[-1] == (
                    "jp", datetime.fromisoformat(start).replace(tzinfo=BEIJING),
                    datetime.fromisoformat(end).replace(tzinfo=BEIJING),
                )
            # Once December is over, the same eight digits select a closed
            # period, including when the default board is used.
            now = datetime(2027, 1, 1, tzinfo=BEIJING)
            for name, first, after in (
                ("进步榜", 1, datetime(2027, 1, 1, tzinfo=BEIJING)),
                ("进步月榜", 1, datetime(2027, 1, 1, tzinfo=BEIJING)),
                ("进步周榜", 7, datetime(2026, 12, 14, tzinfo=BEIJING)),
                ("进步日榜", 8, datetime(2026, 12, 9, tzinfo=BEIJING)),
            ):
                (png,) = await command(f"{name} 20261208")
                assert png.startswith(b"\x89PNG")
                assert ranked[-1] == ("jp", datetime(2026, 12, first, tzinfo=BEIJING), after)
            assert plugin.leaderboards._task is None
            assert not list(tmp_path.glob("leaderboard-*"))
        finally:
            await plugin.terminate()

    asyncio.run(run())
