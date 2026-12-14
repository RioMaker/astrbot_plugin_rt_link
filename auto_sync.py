"""Calendar-based background score sync in Beijing time."""

import asyncio
import re
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone

if __package__:
    from .api_client import KinokoAPIError
else:
    from api_client import KinokoAPIError

BEIJING = timezone(timedelta(hours=8))
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
DEFAULT_INTERVAL = 10
DEFAULT_MAX_RETRIES = 3
MAX_RETRIES = 10
AUTO_SYNC_DEFAULTS = {
    "auto_sync_enabled": False,
    "auto_sync_frequency": "daily",
    "auto_sync_time": "04:00",
    "auto_sync_weekday": "周一",
    "auto_sync_month_day": 1,
    "auto_sync_interval_seconds": DEFAULT_INTERVAL,
    "auto_sync_max_retries": DEFAULT_MAX_RETRIES,
}


@dataclass
class SyncAttempt:
    """Only fixed labels and numeric HTTP codes may reach the log or dashboard."""

    issues: dict[str, str] = field(default_factory=dict)
    retryable: bool = False
    cooldown: int = 0
    stage: str = "读取绑定失败"

    def request_failed(self, feed, error):
        reason = "响应格式或账号校验失败"
        if isinstance(error, KinokoAPIError):
            if error.status is not None:
                reason = f"HTTP {error.status}"
            elif error.temporary:
                reason = "网络超时或中断"
            if error.status == 429:
                self.cooldown = max(self.cooldown, error.retry_after or 60)
            elif error.temporary and error.retry_after:
                self.cooldown = max(self.cooldown, error.retry_after)
            if error.status in (401, 403):
                self.retryable = False
            else:
                self.retryable |= error.temporary
        elif isinstance(error, OSError):
            reason = "网络超时或中断"
            self.retryable = True
        else:
            reason = "接口请求异常"
        self.issues[feed] = reason

    def detail(self, ok):
        notes = [f"{feed} {reason}" for feed, reason in self.issues.items()]
        if not ok and (self.stage or not notes):
            notes.append(self.stage or "请求成绩失败")
        return "，".join(notes)


@dataclass(frozen=True)
class SyncSchedule:
    frequency: str
    at: time
    weekday: int = 0
    month_day: int = 1
    interval_seconds: int = DEFAULT_INTERVAL
    max_retries: int = DEFAULT_MAX_RETRIES

    @classmethod
    def from_config(cls, config):
        config = {
            key: config.get(key, default) for key, default in AUTO_SYNC_DEFAULTS.items()
        }
        frequency = config["auto_sync_frequency"]
        if frequency not in ("daily", "weekly", "monthly"):
            raise ValueError("自动同步频率须选择每天、每周或每月。")
        value = config["auto_sync_time"]
        if not isinstance(value, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value.strip()
        ):
            raise ValueError("自动同步时间须使用北京时间 HH:MM 格式，例如 04:00。")
        at = time.fromisoformat(value.strip())
        interval = config["auto_sync_interval_seconds"]
        if type(interval) is not int or not 1 <= interval <= 300:
            raise ValueError("自动同步账号间隔须为 1 到 300 秒的整数。")
        retries = config["auto_sync_max_retries"]
        if type(retries) is not int or not 0 <= retries <= MAX_RETRIES:
            raise ValueError(f"自动同步重试次数须为 0 到 {MAX_RETRIES} 的整数。")
        weekday_index, month_day = 0, 1
        if frequency == "weekly":
            weekday = config["auto_sync_weekday"]
            if weekday not in WEEKDAYS:
                raise ValueError("每周自动同步须选择周一至周日。")
            weekday_index = WEEKDAYS.index(weekday)
        elif frequency == "monthly":
            day = config["auto_sync_month_day"]
            if type(day) is not int or not 1 <= day <= 31:
                raise ValueError("每月自动同步日期须为 1 到 31 的整数。")
            month_day = day
        return cls(frequency, at, weekday_index, month_day, interval, retries)

    def rotation(self, scheduled_at):
        """Advance by one slot per scheduled period, including across restarts."""
        day = scheduled_at.astimezone(BEIJING).date()
        if self.frequency == "monthly":
            return day.year * 12 + day.month
        if self.frequency == "weekly":
            return day.toordinal() // 7
        return day.toordinal()

    def next_run(self, after: datetime) -> datetime:
        """Return the first scheduled time strictly after the given time."""
        now = after.astimezone(BEIJING)
        candidate = datetime.combine(now.date(), self.at, BEIJING)
        if self.frequency == "monthly":
            last_day = monthrange(candidate.year, candidate.month)[1]
            candidate = candidate.replace(day=min(self.month_day, last_day))
            if candidate <= now:
                following = candidate.replace(day=1) + timedelta(days=32)
                last_day = monthrange(following.year, following.month)[1]
                candidate = following.replace(day=min(self.month_day, last_day))
            return candidate
        if self.frequency == "weekly":
            candidate += timedelta(days=(self.weekday - now.weekday()) % 7)
            return candidate if candidate > now else candidate + timedelta(days=7)
        return candidate if candidate > now else candidate + timedelta(days=1)


class AutoScoreSync:
    def __init__(self, schedule, service, logger, on_complete=None):
        self.schedule = schedule
        self.service = service
        self.logger = logger
        self.on_complete = on_complete
        self.started_at = None
        self._stop = asyncio.Event()
        self._task = None

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="rtlink-auto-score-sync")

    async def close(self):
        self._stop.set()
        if self._task is not None:
            # Score sync uses worker threads for SQLite. Let the in-flight account
            # finish before the plugin closes its databases.
            await self._task

    async def _run(self):
        scheduled_at = self.schedule.next_run(datetime.now(BEIJING))
        self.logger.info(
            f"rt_link：下次自动同步成绩时间 {scheduled_at:%Y-%m-%d %H:%M}（北京时间）"
        )
        while not self._stop.is_set():
            remaining = (scheduled_at - datetime.now(BEIJING)).total_seconds()
            if remaining > 0:
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=min(remaining, 60)
                    )
                except asyncio.TimeoutError:
                    continue
                return

            self.started_at = datetime.now(BEIJING).isoformat(timespec="seconds")
            try:
                await self.service.sync_bound_scores(
                    self._stop, self.logger,
                    interval_seconds=self.schedule.interval_seconds,
                    max_retries=self.schedule.max_retries,
                    rotation=self.schedule.rotation(scheduled_at),
                )
                if self.on_complete:
                    await self.on_complete()
            except Exception as error:  # noqa: BLE001 -- keep background scheduler alive
                self.logger.warning(
                    f"rt_link：自动同步任务发生异常（{type(error).__name__}），等待下一次计划重试。"
                )
            finally:
                self.started_at = None
            scheduled_at = self.schedule.next_run(
                max(scheduled_at, datetime.now(BEIJING))
            )
