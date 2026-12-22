"""Command-line entry point for the automation platform."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from pathlib import Path

from automation_platform.config import (
    AppSettings,
    JobConfig,
    NotificationConfig,
    PDFAnalysisConfig,
    ScheduleConfig,
    ScheduleType,
    WebsiteConfig,
)
from automation_platform.db.repository import PlatformRepository
from automation_platform.logging_utils import configure_logging
from automation_platform.scheduler.service import run_scheduler_forever
from automation_platform.workflow.runner import WorkflowRunner


def _get_repo_and_settings() -> tuple[PlatformRepository, AppSettings]:
    settings = AppSettings()
    settings.ensure_dirs()
    configure_logging(settings.log_level, log_file=settings.data_dir / "platform.log")
    return PlatformRepository(settings.db_path), settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autoplatform",
        description="Configurable document monitoring, PDF analysis, LLM routing & WhatsApp platform",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="Initialize SQLite database and apply migrations")
    sub.add_parser("list-jobs", help="List configured automation jobs")

    p_create = sub.add_parser("create-job", help="Create a new job from flags or JSON file")
    p_create.add_argument("--config-json", type=str, help="Path to job configuration JSON (no secrets)")
    p_create.add_argument("--name", type=str, help="Job name")
    p_create.add_argument("--url", type=str, help="Website URL")
    p_create.add_argument("--keywords", type=str, default="", help="Comma-separated keywords")
    p_create.add_argument("--exact-phrases", type=str, default="", help="Comma-separated exact phrases")
    p_create.add_argument("--language", type=str, default="English", help="Analysis/notification language")
    p_create.add_argument("--schedule", type=str, default="manual", choices=[s.value for s in ScheduleType])
    p_create.add_argument("--allow-local", action="store_true", help="Allow localhost URLs (testing only)")

    p_run = sub.add_parser("run-job", help="Execute a job immediately")
    p_run.add_argument("job_id", help="Job ID or exact job name")
    p_run.add_argument("--resume", type=str, default=None, help="Resume an interrupted execution ID")

    sub.add_parser("run-scheduler", help="Run the persistent job scheduler daemon")

    p_dash = sub.add_parser("dashboard", help="Launch the local Streamlit dashboard")
    p_dash.add_argument("--port", type=int, default=8501)

    args = parser.parse_args(argv)
    repo, settings = _get_repo_and_settings()

    if args.command == "init-db":
        print(f"Database ready at {settings.db_path}")
        return 0

    if args.command == "list-jobs":
        jobs = repo.list_jobs()
        if not jobs:
            print("No jobs configured.")
            return 0
        for j in jobs:
            print(f"{j['job_id']} | {j['status']:10s} | {j['name']} | {j['website_url']} | next={j['next_run_at']}")
        return 0

    if args.command == "create-job":
        if args.config_json:
            data = json.loads(Path(args.config_json).read_text(encoding="utf-8"))
            cfg = JobConfig.model_validate(data)
        else:
            if not args.name or not args.url:
                print("Error: --name and --url are required when --config-json is omitted", file=sys.stderr)
                return 2
            cfg = JobConfig(
                website=WebsiteConfig(
                    job_name=args.name,
                    website_url=args.url,
                    search_keywords=args.keywords,
                    exact_phrases=args.exact_phrases,
                    allow_local_urls=args.allow_local,
                ),
                pdf_analysis=PDFAnalysisConfig(
                    keywords_to_find=args.keywords,
                    exact_phrases=args.exact_phrases,
                    analysis_language=args.language,
                ),
                notification=NotificationConfig(notification_language=args.language),
                schedule=ScheduleConfig(schedule_type=ScheduleType(args.schedule)),
            )
        job = repo.create_job(cfg)
        print(json.dumps({"job_id": job["job_id"], "name": job["name"], "status": job["status"]}, indent=2))
        return 0

    if args.command == "run-job":
        job = repo.get_job(args.job_id) or repo.get_job_by_name(args.job_id)
        if not job:
            print(f"Job not found: {args.job_id}", file=sys.stderr)
            return 1
        runner = WorkflowRunner(repo=repo, settings=settings)
        res = asyncio.run(runner.run_job(job["job_id"], resume_execution_id=args.resume))
        print(json.dumps(res.__dict__, indent=2, ensure_ascii=False, default=str))
        return 0 if res.status in {"completed", "stopped"} else 1

    if args.command == "run-scheduler":
        runner = WorkflowRunner(repo=repo, settings=settings)
        asyncio.run(run_scheduler_forever(repo, lambda jid: runner.run_job(jid, trigger_type="scheduled")))
        return 0

    if args.command == "dashboard":
        app_path = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"
        return subprocess.call(
            [sys.executable, "-m", "streamlit", "run", str(app_path), "--server.port", str(args.port)]
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
