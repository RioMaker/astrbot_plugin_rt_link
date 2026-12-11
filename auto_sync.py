"""Calendar-based background score sync in Beijing time."""

import asyncio
import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
AUTO_SYNC_DEFAULTS = {
    "auto_sync_enabled": False,
    "auto_sync_frequency": "daily",
    "auto_sync_time": "04:00",
    "auto_sync_weekday": "周一",
    "auto_sync_month_day": 1,
}


@dataclass(frozen=True)
class SyncSchedule:
    frequency: str
    at: time
    weekday: int = 0
    month_day: int = 1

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
        if frequency == "weekly":
            weekday = config["auto_sync_weekday"]
            if weekday not in WEEKDAYS:
                raise ValueError("每周自动同步须选择周一至周日。")
            return cls(frequency, at, weekday=WEEKDAYS.index(weekday))
        if frequency == "monthly":
            day = config["auto_sync_month_day"]
            if type(day) is not int or not 1 <= day <= 31:
                raise ValueError("每月自动同步日期须为 1 到 31 的整数。")
            return cls(frequency, at, month_day=day)
        return cls(frequency, at)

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
    def __init__(self, schedule, service, logger):
        self.schedule = schedule
        self.service = service
        self.logger = logger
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

            try:
                await self.service.sync_bound_scores(self._stop, self.logger)
            except Exception as error:  # noqa: BLE001 -- keep background scheduler alive
                self.logger.warning(
                    f"rt_link：自动同步任务发生异常（{type(error).__name__}），等待下一次计划重试。"
                )
            scheduled_at = self.schedule.next_run(
                max(scheduled_at, datetime.now(BEIJING))
            )
