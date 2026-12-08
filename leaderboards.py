"""Scheduled group leaderboards backed by the saved Rating snapshots."""

import asyncio
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp

if __package__:
    from .account_identity import _onebot_data, onebot_accounts
    from .auto_sync import BEIJING, WEEKDAYS, SyncSchedule
    from .leaderboard_image import LIMIT, render_progress_leaderboard
    from .rating import MAX_PLAYER_RATING, RATING_ALGORITHM_VERSION
else:
    from account_identity import _onebot_data, onebot_accounts
    from auto_sync import BEIJING, WEEKDAYS, SyncSchedule
    from leaderboard_image import LIMIT, render_progress_leaderboard
    from rating import MAX_PLAYER_RATING, RATING_ALGORITHM_VERSION


RENDERERS = {"progress": render_progress_leaderboard}
GROUP_ID = r"[1-9][0-9]{0,18}"
MAX_AVATAR_BYTES = 256 * 1024
LEADERBOARD_ENABLED_DEFAULT = True
DEFAULT_PROGRESS_DAYS = 7
LEADERBOARD_PLAN_DEFAULTS = {
    "__template_key": "progress",
    "enabled": False,
    "target": "",
    "server": "cn",
    "days": DEFAULT_PROGRESS_DAYS,
    "frequency": "weekly",
    "time": "20:00",
    "weekday": "周一",
    "month_day": 1,
}


def valid_progress_days(days):
    return type(days) is int and 1 <= days <= 365


def default_progress_days(config):
    days = config.get("leaderboard_progress_days")
    return days if valid_progress_days(days) else DEFAULT_PROGRESS_DAYS


@dataclass(frozen=True)
class LeaderboardSchedule:
    template: str
    platform_id: str
    group_id: str
    server: str
    days: int
    clock: SyncSchedule

    @property
    def origin(self):
        if not self.platform_id:
            return self.group_id
        return f"{self.platform_id}:GroupMessage:{self.group_id}"

    @classmethod
    def from_config(cls, config, *, allow_empty_target=False):
        config = LEADERBOARD_PLAN_DEFAULTS | config
        template = config["__template_key"]
        if not isinstance(template, str) or template not in RENDERERS:
            raise ValueError("请选择可用的榜单模板。")
        target = config["target"]
        if not isinstance(target, str):
            raise TypeError("目标群号须为文本。")
        target = target.strip()
        match = re.fullmatch(rf"(?:([^:\s]+):GroupMessage:)?({GROUP_ID})", target)
        if not match and (target or not allow_empty_target):
            raise ValueError("请填写有效的 QQ 群号。")
        platform_id, group_id = match.groups("") if match else ("", "")
        days = config["days"]
        if not valid_progress_days(days):
            raise ValueError("统计天数须为 1 到 365 的整数。")
        server = config["server"]
        if server not in ("cn", "jp", "custom"):
            raise ValueError("请选择菌菌账号所在的服务器。")
        try:
            clock = SyncSchedule.from_config(
                {
                    "auto_sync_frequency": config["frequency"],
                    "auto_sync_time": config["time"],
                    "auto_sync_weekday": config["weekday"],
                    "auto_sync_month_day": config["month_day"],
                }
            )
        except ValueError as error:
            raise ValueError(str(error).replace("自动同步", "榜单发送")) from error
        return cls(template, platform_id, group_id, server, days, clock)


def plan_schedules(plan, *, allow_empty_target=False):
    """Expand a space-separated whitelist, preserving legacy single-group targets."""
    target = plan.get("target", "")
    if not isinstance(target, str):
        raise TypeError("目标群号须为文本。")
    groups = {}
    for origin in target.split() or [""]:
        schedule = LeaderboardSchedule.from_config(
            plan | {"target": origin}, allow_empty_target=allow_empty_target
        )
        previous = groups.setdefault(schedule.group_id, schedule)
        if previous.platform_id != schedule.platform_id:
            raise ValueError(f"群 {schedule.group_id} 只能选择一个发送平台。")
    return groups


def normalize_leaderboard_plans(plans):
    if not isinstance(plans, list):
        raise TypeError("榜单计划须为列表。")
    normalized = []
    for index, item in enumerate(plans, 1):
        try:
            if not isinstance(item, dict) or item.keys() - LEADERBOARD_PLAN_DEFAULTS.keys():
                raise ValueError("计划字段无效。")
            plan = LEADERBOARD_PLAN_DEFAULTS | item
            if type(plan["enabled"]) is not bool:
                raise ValueError("计划开关须为布尔值。")
            groups = plan_schedules(
                plan, allow_empty_target=not plan["enabled"]
            )
            if plan["weekday"] not in WEEKDAYS:
                raise ValueError("每周发送日须选择周一至周日。")
            if type(plan["month_day"]) is not int or not 1 <= plan["month_day"] <= 31:
                raise ValueError("每月发送日须为 1 到 31 的整数。")
        except (ValueError, TypeError) as error:
            raise ValueError(f"计划 {index}：{error}") from error
        plan["target"] = " ".join(item.origin for item in groups.values())
        plan["time"] = next(iter(groups.values())).clock.at.strftime("%H:%M")
        normalized.append(plan)
    return normalized


@dataclass(frozen=True)
class ProgressEntry:
    owner: str
    player_id: str
    nickname: str
    start: Decimal | None
    end: Decimal

    @property
    def gain(self):
        if self.start is None:
            return None
        return round(self.end - self.start, 2) or Decimal(0)

    @property
    def ranked(self):
        return self.gain is not None and self.gain > 0


def _progress(rows, start_at):
    if not rows:
        return None
    first = last = rows[-1]
    if last["algorithm"] != RATING_ALGORITHM_VERSION:
        return None
    if last["captured_at"] <= start_at:
        rows = [last]  # The baseline is also the latest known value.
    # Walk back through a continuous stretch on the same algorithm, catalog and feed.
    # Older rows lack score_source and are still usable within the same version.
    source = last["score_source"]
    version = (last["algorithm"], last["catalog"], last["catalog_schema"])
    for row in reversed(rows[:-1]):
        if (row["algorithm"], row["catalog"], row["catalog_schema"]) != version:
            break
        if source and row["score_source"] and row["score_source"] != source:
            break
        source = source or row["score_source"]
        first = row
        if row["captured_at"] <= start_at:
            break
    before, after = first["rating"], last["rating"]
    if not all(
        type(value) in (int, float) and 0 <= value <= MAX_PLAYER_RATING
        for value in (before, after)
    ):
        return None
    before, after = Decimal(str(before)), Decimal(str(after))
    if first is last:
        # A feed or version change is not a first sync.
        if len(rows) > 1:
            return None
        if last["captured_at"] > start_at and not last.get("repeated_sync"):
            return None, after
        # No change since the baseline, including deduplicated syncs.
    return (before, after) if round(after - before, 2) >= 0 else None


def _rank_progress(db, bindings, members, server, start, end, default_server):
    start_at, end_at = (
        value.astimezone(timezone.utc).isoformat(timespec="seconds")
        for value in (start, end)
    )
    rows = []
    for owner, nickname in members.items():
        binding = bindings.get(owner) or {}
        if (binding.get("server") or default_server) != server:
            continue
        player_id = str(binding.get("player_id") or "")
        if not re.fullmatch(r"[0-9]{1,20}", player_id):
            continue
        snapshots = db.get_rating_progress_snapshots(
            owner, player_id, server, start_at, end_at
        )
        period = _progress(snapshots, start_at)
        if period:
            rows.append(ProgressEntry(owner, player_id, nickname or player_id, *period))
    rows.sort(
        key=lambda entry: (
            entry.gain is None, -(entry.gain or 0), -entry.end, entry.player_id, entry.owner
        )
    )
    by_player = {}
    for entry in rows:
        by_player.setdefault(entry.player_id, entry)
    ranked = [entry for entry in by_player.values() if entry.ranked]
    unranked = [entry for entry in by_player.values() if not entry.ranked]
    return ranked[:LIMIT] + unranked


def _onebot_adapters(context):
    manager = getattr(context, "platform_manager", None)
    adapters = manager.get_insts() if manager else ()
    return {
        adapter.meta().id: adapter for adapter in adapters
        if adapter.meta().name == "aiocqhttp"
    }


async def _group_list(adapters):
    calls = []
    complete = True
    for platform, adapter in adapters.items():
        try:
            client = adapter.get_client()
            for params in onebot_accounts(client):
                calls.append((platform, _onebot_data(client, "get_group_list", **params)))
        except Exception:  # noqa: BLE001 -- keep other platforms available
            complete = False
    groups = {}
    results = await asyncio.gather(*(call for _, call in calls))
    for (platform, _), rows in zip(calls, results):
        if not isinstance(rows, list):
            complete = False
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            group = str(row.get("group_id") or "").strip()
            if not re.fullmatch(GROUP_ID, group):
                continue
            name = row.get("group_name")
            name = name.strip()[:200] if isinstance(name, str) else ""
            if name or (platform, group) not in groups:
                groups[platform, group] = name
    return groups, complete


async def leaderboard_groups(context):
    adapters = _onebot_adapters(context)
    groups, complete = await _group_list(adapters)
    return {
        "items": [
            {"platform_id": platform, "group_id": group, "group_name": name}
            for (platform, group), name in sorted(groups.items(), key=lambda item: item[1])
        ],
        "multiple": len(adapters) > 1,
        "complete": bool(adapters) and complete,
    }


async def _resolve_target(context, schedule, *, directory=None):
    if schedule.platform_id:
        return schedule
    adapters = _onebot_adapters(context)
    if len(adapters) == 1:
        return replace(schedule, platform_id=next(iter(adapters)))
    if directory is None:
        directory = {}
    if not directory:
        groups, complete = await _group_list(adapters)
        directory["complete"] = complete
        for platform, group in groups:
            directory.setdefault(group, []).append(platform)
    matches = directory.get(schedule.group_id, [])
    if not directory["complete"] or len(matches) != 1:
        raise ValueError("无法唯一确定发送平台，请从已有群中选择。")
    return replace(schedule, platform_id=matches[0])


async def _group_members(context, schedule):
    adapter = context.get_platform_inst(schedule.platform_id)
    if adapter is None or adapter.meta().name != "aiocqhttp":
        raise ValueError("找不到目标会话的 OneBot 平台实例。")
    rows = await _onebot_data(
        adapter.get_client(),
        "get_group_member_list",
        group_id=int(schedule.group_id),
    )
    if not isinstance(rows, list):
        raise TypeError("群成员接口未返回列表。")
    members = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        owner = str(row.get("user_id") or "")
        if not re.fullmatch(r"[1-9][0-9]{0,18}", owner):
            continue
        label = str(row.get("card") or row.get("nickname") or "")[:200]
        members[owner] = "".join(char for char in label if char.isprintable()).strip()
    return members


async def _avatar_bytes(session, owner):
    try:
        async with session.get(
            "https://q1.qlogo.cn/g",
            params={"b": "qq", "nk": owner, "s": "100"},
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                return None
            data = bytearray()
            async for chunk in response.content.iter_chunked(16 * 1024):
                data.extend(chunk)
                if len(data) > MAX_AVATAR_BYTES:
                    return None
            return bytes(data)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
        return None


async def _load_avatars(entries):
    if not entries:
        return {}
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=6),
        timeout=aiohttp.ClientTimeout(total=8),
    ) as session:
        avatars = await asyncio.gather(
            *(_avatar_bytes(session, entry.owner) for entry in entries),
            return_exceptions=True,
        )
    return {
        entry.owner: image
        for entry, image in zip(entries, avatars)
        if isinstance(image, bytes) and image
    }


class LeaderboardPublisher:
    def __init__(self, context, service, data_dir, logger):
        self.context = context
        self.service = service
        self.data_dir = data_dir
        self.logger = logger
        self._stop = asyncio.Event()
        self._task = None
        self._schedules = {}
        self._lock = asyncio.Lock()
        self._closed = False

    async def apply_config(self, config):
        async with self._lock:
            while not self._closed:
                schedules = self._configured_schedules(config)
                if schedules == self._schedules:
                    return
                if self._task is not None:
                    await self._stop_worker()
                    # Re-read the plans if another save arrived while stopping.
                    continue
                self._schedules = schedules
                self._stop.clear()
                self._task = asyncio.create_task(
                    self._run(schedules), name="rtlink-leaderboards"
                )
                return

    def _configured_schedules(self, config):
        schedules = {}
        plans = config.get("leaderboard_schedules")
        if (
            config.get("leaderboard_enabled", LEADERBOARD_ENABLED_DEFAULT) is not True
            or not isinstance(plans, list)
        ):
            return schedules
        for index, item in enumerate(plans, 1):
            if not isinstance(item, dict) or item.get("enabled") is not True:
                continue
            try:
                schedules.update(dict.fromkeys(plan_schedules(item).values()))
            except (ValueError, TypeError) as error:
                self.logger.warning(f"rt_link：榜单计划 #{index} 未启用。{error}")
        return schedules

    async def close(self):
        self._closed = True
        async with self._lock:
            await self._stop_worker()

    async def _stop_worker(self):
        self._stop.set()
        if self._task is not None:
            await self._task
            self._task = None
        self._schedules = {}

    async def _run(self, schedules):
        now = datetime.now(BEIJING)
        due = {item: item.clock.next_run(now) for item in schedules}
        while not self._stop.is_set():
            schedule = min(due, key=due.get)
            scheduled_at = due[schedule]
            remaining = (scheduled_at - datetime.now(BEIJING)).total_seconds()
            if remaining > 0:
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=min(remaining, 60)
                    )
                except asyncio.TimeoutError:
                    continue
                return
            batch = [item for item, at in due.items() if at == scheduled_at]
            await self._publish_batch(batch, scheduled_at)
            after = max(scheduled_at, datetime.now(BEIJING))
            for item in batch:
                due[item] = item.clock.next_run(after)

    async def _publish_batch(self, batch, scheduled_at):
        directory = {}
        attempted = set()
        for schedule in batch:
            if self._stop.is_set():
                return
            try:
                resolved = await _resolve_target(self.context, schedule, directory=directory)
                if resolved in attempted or self._stop.is_set():
                    continue
                attempted.add(resolved)
                await self._publish(resolved, scheduled_at)
            except Exception as error:  # noqa: BLE001 -- isolate group failures
                self.logger.warning(
                    f"rt_link：定时榜单发送失败（{schedule.origin}，{type(error).__name__}）。"
                )

    async def preview(self, config, platform, group):
        """Render for the requesting group, even when the timer is paused."""
        if not re.fullmatch(GROUP_ID, group):
            raise ValueError("无法识别当前群号。")
        schedule = None
        plans = config.get("leaderboard_schedules")
        for item in plans if isinstance(plans, list) else ():
            if not isinstance(item, dict):
                continue
            try:
                candidate = plan_schedules(item).get(group)
            except (ValueError, TypeError):
                continue
            if (
                candidate is not None
                and candidate.template == "progress"
                and candidate.platform_id in ("", platform)
            ):
                if item.get("enabled") is True:
                    schedule = candidate
                    break
                if schedule is None:
                    schedule = candidate
        if schedule is None:
            schedule = LeaderboardSchedule.from_config(
                {"target": group, "days": default_progress_days(config)}
            )
        schedule = replace(schedule, platform_id=platform)
        return await self._render(schedule, datetime.now(BEIJING))

    async def _render(self, schedule, end, folder=None):
        start = end - timedelta(days=schedule.days)
        members = await _group_members(self.context, schedule)
        bindings = await self.service.store.load()
        entries = await asyncio.to_thread(
            _rank_progress,
            self.service.db,
            bindings,
            members,
            schedule.server,
            start,
            end,
            self.service.default_server,
        )
        if folder is not None and self._stop.is_set():
            return []
        avatars = await _load_avatars(entries)
        pages = max(1, (len(entries) + LIMIT - 1) // LIMIT)
        images = []
        for index in range(pages):
            if folder is not None and self._stop.is_set():
                return []
            offset = index * LIMIT
            output = (
                BytesIO() if folder is None else Path(folder) / f"rt-progress-{index}.png"
            )
            await asyncio.to_thread(
                RENDERERS[schedule.template],
                entries[offset : offset + LIMIT],
                avatars,
                start,
                end,
                output,
                page=index + 1,
                pages=pages,
            )
            images.append(output.getvalue() if folder is None else output)
        return images

    async def _publish(self, schedule, end):
        from astrbot.api.event import MessageChain

        with TemporaryDirectory(prefix="leaderboard-", dir=self.data_dir) as folder:
            paths = await self._render(schedule, end, folder)
            if paths and not self._stop.is_set():
                chain = MessageChain()
                for path in paths:
                    chain = chain.file_image(str(path))
                sent = await asyncio.wait_for(
                    self.context.send_message(schedule.origin, chain),
                    timeout=30,
                )
                if not sent:
                    raise RuntimeError("AstrBot 未找到群聊会话。")
