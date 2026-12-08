"""Progress ranking, template rendering and the plugin's scheduled send path."""

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import mock_astrbot as mock
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
mock.install()

import leaderboards as boards
import main
from auto_sync import BEIJING, SyncSchedule
from leaderboard_image import BACKGROUND, render_progress_leaderboard
from rating import RATING_ALGORITHM_VERSION
from storage import ScoreDatabase

END = datetime(2026, 12, 7, 20, tzinfo=BEIJING)
START = END - timedelta(days=7)
TARGET = "qq-adapter:GroupMessage:123456789"


def _snapshot(
    db, owner, player, when, rating, *, server="cn", feed=None, version="test"
):
    db.add_rating_snapshot(
        owner,
        "sync",
        {
            "meta": {"playerId": player, "server": server},
            "summary": {"rating": rating},
            "algorithmVersion": RATING_ALGORITHM_VERSION,
            "catalogVersion": version,
            "catalogSchemaVersion": 2,
            "scoreSource": feed,
        },
        when.astimezone(timezone.utc).isoformat(timespec="seconds"),
    )


def test_rank_uses_window_identity_and_comparable_snapshots(tmp_path):
    db = ScoreDatabase(tmp_path / "scores.db")
    try:
        members, bindings = {}, {}
        for number in range(1, 25):
            owner, player = str(10000 + number), f"31{number:06d}"
            members[owner] = f"玩家 {number}"
            bindings[owner] = {"player_id": player, "server": "cn"}
            _snapshot(db, owner, player, START - timedelta(days=2), 6.9)
            _snapshot(db, owner, player, START, 7)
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

        ranked = boards._rank_progress(db, bindings, members, "cn", START, END, "cn")
        assert len(ranked) == 20
        assert ranked[0].player_id == "00000002"
        assert (ranked[0].start, ranked[0].gain) == (Decimal(8), Decimal("0.30"))
        assert (ranked[1].owner, ranked[1].gain) == ("10024", Decimal("0.24"))
        assert all(
            entry.owner not in {duplicate, switched, no_member} for entry in ranked
        )
        assert ranked[-1].player_id == "31000006"
    finally:
        db.close()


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
    render_progress_leaderboard(entries, {"4": portrait.getvalue()}, START, END, path)
    with Image.open(path) as result, Image.open(BACKGROUND) as background:
        assert result.format == "PNG"
        assert result.size == (1120, 1400)
        assert result.getpixel((242, 610)) == (240, 40, 69)
        assert result.getpixel((225, 593)) == background.getpixel((225, 593))


@pytest.mark.parametrize("target", [TARGET, "123456789"])
def test_configured_schedule_sends_png_and_cleans_up(tmp_path, monkeypatch, target):
    schema = json.loads(
        (Path(main.__file__).parent / "_conf_schema.json").read_text(encoding="utf-8")
    )
    fields = schema["leaderboard_schedules"]["templates"]["progress"]["items"]
    template = {key: value["default"] for key, value in fields.items()}
    plan = {**template, "__template_key": "progress", "enabled": True, "target": target}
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
            _snapshot(plugin.db, "12345", "00001234", START, 7.5)
            _snapshot(plugin.db, "12345", "00001234", END, 8.5)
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
            sent.append((schedule.origin, schedule.days, end))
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
        assert sent == [(TARGET, 30, END), ("other:GroupMessage:222", 30, END)]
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
                {"target": "111 123456789", "days": 14, "server": "jp", "enabled": True},
            ],
        }
        plugin = main.RTLinkPlugin(context, config)
        ranked = []

        def rank(db, bindings, members, server, start, end, default):
            ranked.append((server, (end - start).days))
            return []

        monkeypatch.setattr(boards, "_rank_progress", rank)

        async def command(name, group="123456789"):
            event = mock.AstrMessageEvent("123", not group, False, "/rtlink " + name, group_id=group)
            event.chain_result = lambda chain: chain[0]
            return [reply async for reply in plugin.rtlink(event)]

        try:
            await plugin.initialize()
            assert "群内" in (await command("进步榜", ""))[0]
            assert "用法" in (await command("进步榜 88888"))[0]
            assert not calls
            for name, group, days in (
                ("进步榜", "123456789", 21),
                ("RT 进步榜", "98765", 21),
                ("RT进步榜", "98765", 0),
            ):
                config["leaderboard_progress_days"] = days
                (png,) = await command(name, group)
                with Image.open(BytesIO(png)) as image:
                    assert image.format == "PNG" and image.size == (1120, 626)
                assert calls[-1] == ("get_group_member_list", {"group_id": int(group)})
            assert ranked == [("jp", 14), ("cn", 21), ("cn", 7)]
            assert plugin.leaderboards._task is None
            assert not list(tmp_path.glob("leaderboard-*"))
        finally:
            await plugin.terminate()

    asyncio.run(run())
