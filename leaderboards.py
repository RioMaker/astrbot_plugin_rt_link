"""Scheduled group leaderboards backed by the saved Rating snapshots."""

import asyncio
import re
import time
from calendar import monthrange
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import aiohttp

if __package__:
    from .account_identity import _onebot_data, onebot_accounts
    from .auto_sync import BEIJING, WEEKDAYS, SyncSchedule
    from .leaderboard_image import LIMIT, render_progress_leaderboard
    from .rating import MAX_PLAYER_RATING, RATING_ALGORITHM_VERSION, TOTAL_RT_DIGITS
else:
    from account_identity import _onebot_data, onebot_accounts
    from auto_sync import BEIJING, WEEKDAYS, SyncSchedule
    from leaderboard_image import LIMIT, render_progress_leaderboard
    from rating import MAX_PLAYER_RATING, RATING_ALGORITHM_VERSION, TOTAL_RT_DIGITS


RENDERERS = {"progress": render_progress_leaderboard}
GROUP_ID = r"[1-9][0-9]{0,18}"
MAX_AVATAR_BYTES = 256 * 1024
MAX_LEADERBOARD_PAGES = 4
AVATAR_CACHE_TTL = 1800
AVATAR_CACHE_MAX = 512
_AVATAR_CACHE: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
LEADERBOARD_ENABLED_DEFAULT = True
PROGRESS_PERIODS = ("day", "week", "month")
DEFAULT_PROGRESS_PERIOD = "month"
LEADERBOARD_PLAN_DEFAULTS = {
    "__template_key": "progress",
    "enabled": False,
    "target": "",
    "server": "cn",
    "period": DEFAULT_PROGRESS_PERIOD,
    "period_mode": "current",  # Preserve the behavior of existing plans.
    "frequency": "weekly",
    "time": "20:00",
    "weekday": "周一",
    "month_day": 1,
}


def default_progress_period(config):
    period = config.get("leaderboard_progress_period")
    return period if period in PROGRESS_PERIODS else DEFAULT_PROGRESS_PERIOD


def progress_window(period, at):
    """Beijing calendar boundaries [start, end). Year is for internal summaries only."""
    midnight = at.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return midnight, midnight + timedelta(days=1)
    if period == "week":
        start = midnight - timedelta(days=midnight.weekday())
        return start, start + timedelta(days=7)
    if period == "month":
        start = midnight.replace(day=1)
        return start, (start + timedelta(days=31)).replace(day=1)
    if period == "year":
        start = midnight.replace(month=1, day=1)
        return start, start.replace(year=start.year + 1)
    raise ValueError("无效的统计周期。")


class ProgressDateError(ValueError):
    """A date error safe to show in group chat."""


def progress_query_window(period, text, now):
    """Resolve a calendar date, using Beijing's current date for omitted parts."""
    now = now.astimezone(BEIJING)
    text = text.strip()
    if not text:
        return progress_window(period, now)

    year, month, day = now.year, now.month, 1 if period == "month" else now.day
    day_explicit = False
    try:
        chinese = re.fullmatch(
            r"(?:(\d{4})年)?(?:(\d{1,2})月)?(?:(\d{1,2})[日号])?", text
        )
        if chinese:
            y, m, d = chinese.groups()
            year, month, day = int(y or year), int(m or month), int(d or day)
            day_explicit = d is not None
        else:
            if re.fullmatch(r"\d{6}(?:\d{2})?", text):
                text = "-".join(filter(None, (text[:4], text[4:6], text[6:])))
            text = re.sub(r"[./]|\s+", "-", text)
            full = re.fullmatch(r"(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?", text)
            short = re.fullmatch(r"(\d{1,2})-(\d{1,2})", text)
            if full:
                y, m, d = full.groups()
                year, month, day = int(y), int(m or month), int(d or day)
                day_explicit = d is not None
            elif short:
                month, day = map(int, short.groups())
                day_explicit = True
            elif re.fullmatch(r"\d{1,2}", text):
                if period == "month":
                    month = int(text)
                else:
                    day = int(text)
                    day_explicit = True
            else:
                raise ValueError
        if year < 2 or not 1 <= month <= 12:
            raise ValueError
        if not day_explicit:
            day = min(day, monthrange(year, month)[1])
        target = now.replace(year=year, month=month, day=day)
        start, end = progress_window(period, target)
    except (ValueError, OverflowError) as error:
        raise ProgressDateError(
            "日期无效。用法：/rtlink 进步日榜 2026-12-05、进步周榜 2026-12-05"
            " 或进步月榜 2026-11。省略日期查看当前榜单。"
        ) from error
    if start > now:
        raise ProgressDateError("该统计周期尚未开始，请选择当前或过去的日期。")
    return start, end


@dataclass(frozen=True)
class LeaderboardSchedule:
    template: str
    platform_id: str
    group_id: str
    server: str
    period: str
    period_mode: str
    clock: SyncSchedule

    def send_window(self, scheduled_at):
        start, end = progress_window(self.period, scheduled_at)
        if self.period_mode == "previous":
            return progress_window(self.period, start - timedelta(days=1))
        return start, end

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
        period = config["period"]
        if period not in PROGRESS_PERIODS:
            raise ValueError("请选择进步日榜、周榜或月榜。")
        period_mode = config["period_mode"]
        if period_mode not in ("current", "previous"):
            raise ValueError("请选择本期或上期。")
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
        return cls(template, platform_id, group_id, server, period, period_mode, clock)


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
    start: Decimal | None  # Baseline within the most recent scoring version.
    end: Decimal
    pending: Literal["sync", "comparison"] | None = None
    prior_gain: Decimal = Decimal(0)

    @property
    def gain(self):
        if self.start is None:
            return None
        return round(self.prior_gain + self.end - self.start, TOTAL_RT_DIGITS) or Decimal(0)

    @property
    def ranked(self):
        return self.gain is not None and self.gain > 0

    @property
    def newcomer(self):
        return self.start is None and self.pending is None


def _version_bounds(rows, start_at):
    """Pick one comparable feed in a continuous version, newest observations first."""
    by_feed = {}
    for row in rows:
        if row["score_source"]:
            by_feed.setdefault(row["score_source"], []).append(row)
    comparable = [
        points for points in by_feed.values()
        if len(points) > 1 and points[0]["captured_at"] >= start_at
    ]
    if not comparable:
        return None
    # A temporary fallback to another feed does not erase confirmed progress.
    points = max(
        comparable,
        key=lambda series: (series[0]["score_source"] == "kinoko", series[0]["captured_at"]),
    )
    return Decimal(str(points[-1]["rating"])), Decimal(str(points[0]["rating"]))


def _progress(rows, start_at, *, historical):
    rated = [
        row for row in rows
        if type(row["rating"]) in (int, float) and 0 <= row["rating"] <= MAX_PLAYER_RATING
    ]
    if not rated:
        return None

    # Keep version runs separate even when a rollback restores an earlier version.
    versions = groupby(
        (row for row in reversed(rated) if row["algorithm"]),
        key=itemgetter("algorithm", "catalog", "catalog_schema"),
    )
    _, current = next(versions, (None, ()))
    known = [row for row in current if row["score_source"]]
    last_reading = rated[-1]
    last = known[0] if known else last_reading
    latest = Decimal(str(last["rating"]))
    bounds = _version_bounds(known, start_at)
    prior_gain = Decimal(0)
    for _, segment in versions:
        pair = _version_bounds(segment, start_at)
        if pair is not None:
            before, after = pair
            prior_gain += after - before
            # One new reading establishes a baseline without erasing older gains.
            if bounds is None:
                bounds = latest, latest

    if bounds is not None:
        return (*bounds, None, prior_gain)

    if (
        not known
        or (not historical and last["algorithm"] != RATING_ALGORITHM_VERSION)
        or last["captured_at"] < start_at <= last_reading["captured_at"]
    ):
        return None, Decimal(str(last_reading["rating"])), "sync"

    if last["captured_at"] < start_at:
        return latest, latest, None
    if len(rated) == 1:
        return None, latest, None
    return None, latest, "comparison"


def _rank_progress(db, bindings, members, server, start, end, default_server, *, historical=False):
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
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", player_id):
            continue
        snapshots = db.get_rating_progress_snapshots(
            owner, player_id, server, start_at, end_at
        )
        period = _progress(snapshots, start_at, historical=historical)
        if period:
            entry = ProgressEntry(owner, player_id, nickname or player_id, *period)
            if entry.gain is None or entry.gain >= 0:
                rows.append(entry)
    rows.sort(
        key=lambda entry: (
            entry.gain is None, -(entry.gain or 0), entry.pending == "sync",
            -entry.end, entry.player_id, entry.owner
        )
    )
    by_player = {}
    for entry in rows:
        by_player.setdefault(entry.player_id, entry)
    ranked = [entry for entry in by_player.values() if entry.ranked][:LIMIT]
    unranked = [entry for entry in by_player.values() if not entry.ranked]
    max_unranked = max(0, LIMIT * MAX_LEADERBOARD_PAGES - len(ranked))
    return ranked + unranked[:max_unranked]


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
    client = adapter.get_client()
    accounts = onebot_accounts(client)
    rows = None
    for params in accounts:
        candidate = await _onebot_data(
            client,
            "get_group_member_list",
            timeout=10,
            group_id=int(schedule.group_id),
            **params,
        )
        if isinstance(candidate, list):
            rows = candidate
            break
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
    now = time.monotonic()
    result = {}
    missing = []
    seen = set()
    for entry in entries:
        owner = entry.owner
        if owner in seen:
            continue
        seen.add(owner)
        cached = _AVATAR_CACHE.get(owner)
        if cached is not None and cached[0] > now:
            _AVATAR_CACHE.move_to_end(owner)
            result[owner] = cached[1]
        else:
            missing.append(owner)
    if missing:
        sem = asyncio.Semaphore(6)

        async def _fetch(session, owner):
            async with sem:
                return await _avatar_bytes(session, owner)

        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=6),
            timeout=aiohttp.ClientTimeout(total=8),
        ) as session:
            avatars = await asyncio.gather(
                *(_fetch(session, owner) for owner in missing),
                return_exceptions=True,
            )
        expires = time.monotonic() + AVATAR_CACHE_TTL
        for owner, image in zip(missing, avatars):
            if isinstance(image, bytes) and image:
                result[owner] = image
                _AVATAR_CACHE[owner] = (expires, image)
                _AVATAR_CACHE.move_to_end(owner)
                while len(_AVATAR_CACHE) > AVATAR_CACHE_MAX:
                    _AVATAR_CACHE.popitem(last=False)
    return result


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
                if schedules == self._schedules and (
                    not schedules or (self._task is not None and not self._task.done())
                ):
                    return
                if self._task is not None:
                    await self._stop_worker()
                    # Re-read the plans if another save arrived while stopping.
                    continue
                if not schedules:
                    self._schedules = {}
                    return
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
        while not self._stop.is_set() and due:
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
            try:
                await self._publish_batch(batch, scheduled_at)
            except Exception as error:  # noqa: BLE001 -- keep background scheduler alive
                self.logger.warning(
                    f"rt_link：定时榜单批次执行异常（{type(error).__name__}）。"
                )
            after = max(scheduled_at, datetime.now(BEIJING))
            for item in batch:
                due[item] = item.clock.next_run(after)

    def _delivery_key(self, resolved, scheduled_at):
        start, end = resolved.send_window(scheduled_at)
        return "|".join((
            resolved.origin,
            resolved.template,
            resolved.server,
            resolved.period,
            start.isoformat(),
            end.isoformat(),
            scheduled_at.isoformat(timespec="minutes"),
        ))

    def _already_delivered(self, key):
        db = getattr(self.service, "db", None)
        if db is None:
            return False
        sent = db.kv_get("leaderboard_sent_v1", [])
        return isinstance(sent, list) and key in sent

    def _mark_delivered(self, key):
        db = getattr(self.service, "db", None)
        if db is None:
            return
        sent = db.kv_get("leaderboard_sent_v1", [])
        if not isinstance(sent, list):
            sent = []
        if key not in sent:
            sent = [*sent[-127:], key]
            db.kv_set("leaderboard_sent_v1", sent)

    async def _publish_batch(self, batch, scheduled_at):
        directory = {}
        attempted = set()
        for schedule in batch:
            if self._stop.is_set():
                return
            try:
                resolved = await _resolve_target(self.context, schedule, directory=directory)
                key = self._delivery_key(resolved, scheduled_at)
                if key in attempted or self._stop.is_set():
                    continue
                attempted.add(key)
                if await asyncio.to_thread(self._already_delivered, key):
                    continue
                await self._publish(resolved, scheduled_at)
                await asyncio.to_thread(self._mark_delivered, key)
            except Exception as error:  # noqa: BLE001 -- isolate group failures
                self.logger.warning(
                    f"rt_link：定时榜单发送失败（{schedule.origin}，{type(error).__name__}）。"
                )

    async def preview(self, config, platform, group, period=None, date_text=""):
        """Render for the requesting group, even when the timer is paused."""
        if not re.fullmatch(GROUP_ID, group):
            raise ValueError("无法识别当前群号。")
        if period is None:
            period = default_progress_period(config)
        if period not in PROGRESS_PERIODS:
            raise ValueError("请选择进步日榜、周榜或月榜。")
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
            default_server = getattr(self.service, "default_server", "cn")
            if default_server not in ("cn", "jp", "custom"):
                default_server = "cn"
            schedule = LeaderboardSchedule.from_config(
                {"target": group, "server": default_server}
            )
        schedule = replace(schedule, platform_id=platform, period=period)
        now = datetime.now(BEIJING)
        return await self._render(schedule, now, progress_query_window(period, date_text, now))

    async def _render(self, schedule, at, window, folder=None):
        start, end = window
        # Snapshots use second precision. Include the query second, never next midnight.
        cutoff = min(end, at.replace(microsecond=0) + timedelta(seconds=1))
        members = await _group_members(self.context, schedule)
        bindings = await self.service.store.load()
        entries = await asyncio.to_thread(
            _rank_progress,
            self.service.db,
            bindings,
            members,
            schedule.server,
            start,
            cutoff,
            self.service.default_server,
            historical=at >= end,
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
                period=schedule.period,
                as_of=at,
                page=index + 1,
                pages=pages,
            )
            images.append(output.getvalue() if folder is None else output)
        return images

    async def _publish(self, schedule, scheduled_at):
        from astrbot.api.event import MessageChain

        with TemporaryDirectory(prefix="leaderboard-", dir=self.data_dir) as folder:
            paths = await self._render(
                schedule, scheduled_at, schedule.send_window(scheduled_at), folder
            )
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
