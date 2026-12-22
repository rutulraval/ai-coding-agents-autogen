"""APScheduler-based job scheduling with SQLite persistence and missed-run handling."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from automation_platform.config import JobConfig, MissedRunPolicy, ScheduleType
from automation_platform.db.repository import PlatformRepository

logger = logging.getLogger("automation_platform.scheduler")


def build_trigger(job_config: JobConfig) -> Optional[IntervalTrigger | CronTrigger]:
    """Translate a JobConfig.schedule into an APScheduler trigger."""
    sc = job_config.schedule
    if sc.schedule_type == ScheduleType.MANUAL:
        return None
    tz = ZoneInfo(sc.timezone)
    start_dt = (
        datetime.combine(sc.start_date, datetime.min.time(), tzinfo=tz) if sc.start_date else None
    )
    end_dt = (
        datetime.combine(sc.end_date, datetime.max.time(), tzinfo=tz) if sc.end_date else None
    )

    if sc.schedule_type == ScheduleType.INTERVAL_MINUTES:
        return IntervalTrigger(minutes=sc.interval_value, start_date=start_dt, end_date=end_dt, timezone=tz)
    if sc.schedule_type == ScheduleType.INTERVAL_HOURS:
        return IntervalTrigger(hours=sc.interval_value, start_date=start_dt, end_date=end_dt, timezone=tz)
    if sc.schedule_type == ScheduleType.DAILY:
        hour, minute = (int(p) for p in sc.run_time.split(":"))
        return CronTrigger(hour=hour, minute=minute, start_date=start_dt, end_date=end_dt, timezone=tz)
    if sc.schedule_type == ScheduleType.WEEKLY:
        hour, minute = (int(p) for p in sc.run_time.split(":"))
        return CronTrigger(
            day_of_week=sc.day_of_week, hour=hour, minute=minute, start_date=start_dt, end_date=end_dt, timezone=tz
        )
    if sc.schedule_type == ScheduleType.CRON:
        assert sc.cron_expression is not None
        minute, hour, day, month, day_of_week = sc.cron_expression.split()
        return CronTrigger(
            minute=minute,
            hour=hour,
            day=day,
            month=month,
            day_of_week=day_of_week,
            start_date=start_dt,
            end_date=end_dt,
            timezone=tz,
        )
    return None


class SchedulerService:
    """Manages independent scheduled jobs backed by SQLite job records."""

    def __init__(
        self,
        repo: PlatformRepository,
        run_job_callback: Callable[[str], Awaitable[Any]],
    ):
        self.repo = repo
        self.run_job_callback = run_job_callback
        self.scheduler = AsyncIOScheduler()
        self._running = False

    def start(self) -> None:
        if self._running:
            return
        self.scheduler.start()
        self._running = True
        self.sync_jobs_from_db()
        logger.info("SchedulerService started")

    def shutdown(self, wait: bool = True) -> None:
        if not self._running:
            return
        self.scheduler.shutdown(wait=wait)
        self._running = False
        logger.info("SchedulerService shut down gracefully")

    def sync_jobs_from_db(self) -> int:
        """Register/update/remove scheduled jobs to match persisted SQLite state."""
        jobs = self.repo.list_jobs()
        active_ids: set[str] = set()
        scheduled_count = 0

        for row in jobs:
            job_id = row["job_id"]
            cfg: JobConfig = row["config"]
            if row["status"] != "active" or not cfg.enabled:
                self.remove_job(job_id)
                self.repo.set_job_next_run(job_id, None)
                continue

            trigger = build_trigger(cfg)
            if trigger is None:
                self.remove_job(job_id)
                self.repo.set_job_next_run(job_id, None)
                continue

            active_ids.add(job_id)
            misfire_grace = 3600 if cfg.schedule.missed_run_policy == MissedRunPolicy.RUN_ONCE else 60
            max_instances = 5 if cfg.schedule.allow_overlap else 1
            coalesce = cfg.schedule.missed_run_policy == MissedRunPolicy.RUN_ONCE

            ap_job = self.scheduler.add_job(
                self._execute_wrapper,
                trigger=trigger,
                id=job_id,
                args=[job_id],
                replace_existing=True,
                max_instances=max_instances,
                coalesce=coalesce,
                misfire_grace_time=misfire_grace,
            )
            next_run = getattr(ap_job, "next_run_time", None)
            self.repo.set_job_next_run(job_id, next_run.isoformat() if next_run else None)
            scheduled_count += 1

        # Drop orphaned schedules
        for existing in list(self.scheduler.get_jobs()):
            if existing.id not in active_ids:
                self.scheduler.remove_job(existing.id)

        return scheduled_count

    def remove_job(self, job_id: str) -> None:
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)

    def pause_job(self, job_id: str) -> None:
        self.repo.set_job_status(job_id, "paused")
        self.remove_job(job_id)
        self.repo.set_job_next_run(job_id, None)

    def resume_job(self, job_id: str) -> None:
        self.repo.set_job_status(job_id, "active")
        self.sync_jobs_from_db()

    def check_missed_runs(self) -> list[str]:
        """Return job IDs whose persisted next_run_at passed and policy is RUN_ONCE."""
        now = datetime.now(timezone.utc)
        missed: list[str] = []
        for row in self.repo.list_jobs():
            if row["status"] != "active" or not row.get("next_run_at"):
                continue
            cfg: JobConfig = row["config"]
            if cfg.schedule.missed_run_policy != MissedRunPolicy.RUN_ONCE:
                continue
            try:
                due = datetime.fromisoformat(row["next_run_at"])
                if due.tzinfo is None:
                    due = due.replace(tzinfo=timezone.utc)
                if due < now:
                    missed.append(row["job_id"])
            except ValueError:
                continue
        return missed

    async def _execute_wrapper(self, job_id: str) -> None:
        try:
            await self.run_job_callback(job_id)
        except Exception as exc:
            logger.exception("Scheduled job %s failed: %s", job_id, exc)
            self.repo.record_error(
                component="scheduler",
                error_type=type(exc).__name__,
                message=str(exc),
                job_id=job_id,
            )
        finally:
            ap_job = self.scheduler.get_job(job_id)
            next_run = getattr(ap_job, "next_run_time", None) if ap_job else None
            self.repo.set_job_next_run(job_id, next_run.isoformat() if next_run else None)


async def run_scheduler_forever(repo: PlatformRepository, run_job_callback: Callable[[str], Awaitable[Any]]) -> None:
    """Run scheduler loop until interrupted, with graceful shutdown."""
    service = SchedulerService(repo=repo, run_job_callback=run_job_callback)
    service.start()
    try:
        for missed_id in service.check_missed_runs():
            logger.info("Executing missed job %s (policy=run_once)", missed_id)
            asyncio.create_task(service._execute_wrapper(missed_id))
        while True:
            await asyncio.sleep(30)
            service.sync_jobs_from_db()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        service.shutdown(wait=False)
