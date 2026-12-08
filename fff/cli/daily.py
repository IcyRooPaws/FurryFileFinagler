"""``fff daily``: run the standard archive, search, and library-maintenance sequence.

0. ``fff db backup``         back up the databases first (``backup.in_daily``, ``--skip-backup``)
1. ``fff fluffle search``     find image sources and process matches
2. ``fff sort workflow``      sort and organize downloaded files
3. ``fff e621 sync``          sync favorites and downloads (``--skip-ai``: step 4 does that)
4. ``fff e621 ai process``    AI post processing, its own stage so it runs even if the sync fails
5. ``fff sort workflow``      organize files downloaded by the e621 sync
6. ``fff fa sync-external``   sync external FurAffinity sources

Stages run one after another, and only one ``fff daily`` runs at a time (a second one
exits with code 1 without running anything).

When the run ends it writes a report of everything the stages did (files moved, renamed,
copied and deleted, warnings and errors, and the numbers each stage reports) to
logs/daily/<started>.html, deletes reports older than daily_report.keep_days, and emails it
if daily_report.email.enabled (see fff/cli/daily_report.py). The FFF Manager's Daily reports
tool lists them.

By default, a failed stage doesn't stop the run (unless --stop-on-error). Each stage
runs as its own ``fff`` process (so logging setup, signal handlers and exit calls
can't interfere with each other), with the same --env / --config. It adds no logic of its
own: running the six commands by hand does exactly the same.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from fff.cli import daily_report
from fff.common import config as fff_config
from fff.common import run_report
from fff.common.single_instance import AlreadyRunning, single_instance

# (skip key, fff command, label).
STAGES = [
    ("backup", ["db", "backup"], "Database backup"),
    ("fluffle", ["fluffle", "search"], "Reverse-image source search"),
    ("sort", ["sort", "workflow"], "Library workflow (1st)"),
    ("e621", ["e621", "sync"], "e621 favorites sync"),
    ("ai", ["e621", "ai", "process"], "AI post processing"),
    ("sort", ["sort", "workflow"], "Library workflow (2nd)"),
    ("fa_sync", ["fa", "sync-external"], "External FA sources sync"),
]


def add_arguments(p) -> None:
    p.add_argument("--skip-backup", action="store_true",
                   help="Don't run 'fff db backup' first (also off when backup.in_daily is false)")
    p.add_argument("--skip-e621", action="store_true", help="Don't run 'fff e621 sync'")
    p.add_argument("--skip-ai", action="store_true",
                   help="Don't run 'fff e621 ai process' (the e621 sync then does the AI processing itself)")
    p.add_argument("--skip-fluffle", action="store_true", help="Don't run 'fff fluffle search'")
    p.add_argument("--skip-sort", action="store_true", help="Don't run 'fff sort workflow' (either time)")
    p.add_argument("--skip-fa-sync", action="store_true", help="Don't run the final 'fff fa sync-external'")
    p.add_argument("--skip-favorites", action="store_true",
                   help="Pass --skip-favorites to 'fff e621 sync' (no favorites fetch)")
    p.add_argument("--stop-on-error", action="store_true",
                   help="Stop after a stage fails (default: run the remaining stages anyway)")
    p.add_argument("--dry-run", action="store_true", help="Only print the commands that would run")
    p.add_argument("--email-test", action="store_true",
                   help="Email the newest daily report now (checks the daily_report.email settings) and exit")


def plan(args) -> list[tuple[str, list[str], str]]:
    stages = []
    from fff.common import backup

    for key, argv, label in STAGES:
        if getattr(args, f"skip_{key}"):
            continue
        if key == "backup" and not backup.settings()["in_daily"]:
            continue
        argv = list(argv)
        if key == "e621" and args.skip_favorites:
            argv.append("--skip-favorites")
        if key == "e621" and not args.skip_ai:
            argv.append("--skip-ai")  # the AI stage right after does it
        stages.append((key, argv, label))
    return stages


def _global_args(args) -> list[str]:
    out = []
    if getattr(args, "env", None):
        out += ["--env", args.env]
    if getattr(args, "config", None):
        out += ["--config", args.config]
    return out


def run(args, runner=subprocess.run) -> int:
    if getattr(args, "email_test", False):
        return email_test(args)
    stages = plan(args)
    base = [sys.executable, "-m", "fff"] + _global_args(args)
    if not stages:
        print("Nothing to run (every stage skipped).")
        return 0
    if args.dry_run:
        for i, (_, argv, label) in enumerate(stages, 1):
            print(f"{i}. {label}: fff {' '.join(_global_args(args) + argv)}")
        return 0

    try:
        with single_instance("daily"):
            return _run_stages(args, stages, base, runner)
    except AlreadyRunning as exc:
        print(f"[fff daily] Not starting: {exc}. Wait for it to finish, or stop it first.")
        return 1


@contextmanager
def _recording(run_dir: Path, stage_key: str):
    """Make the stage process started inside record its work for the report (fff.common.run_report)."""
    saved = {name: os.environ.get(name) for name in (run_report.ENV_DIR, run_report.ENV_STAGE)}
    os.environ[run_report.ENV_DIR] = str(run_dir)
    os.environ[run_report.ENV_STAGE] = stage_key
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _run_stages(args, stages, base, runner) -> int:
    results = []
    started = datetime.now()
    stamp = f"{started:%Y%m%d_%H%M%S}"
    run_dir = daily_report.report_dir() / f"{stamp}.run"
    for i, (key, argv, label) in enumerate(stages, 1):
        print(f"\n{'=' * 70}\n[fff daily] {i}/{len(stages)} {label}: fff {' '.join(argv)}\n{'=' * 70}", flush=True)
        t0 = time.time()
        try:
            with _recording(run_dir, f"{i:02d}"):
                code = runner(base + argv).returncode
        except KeyboardInterrupt:
            results.append((label, argv, 130, time.time() - t0))
            print("\n[fff daily] interrupted")
            break
        results.append((label, argv, code, time.time() - t0))
        if code != 0 and args.stop_on_error:
            print(f"[fff daily] {label} failed (exit {code}); stopping (--stop-on-error)")
            break

    summary = [f"fff daily started {started:%Y-%m-%d %H:%M:%S}, environment args: {_global_args(args) or 'default'}"]
    for label, argv, code, secs in results:
        summary.append(f"  {'OK  ' if code == 0 else 'FAIL'} {label:<30} exit {code:<4} {secs / 60:6.1f} min  (fff {' '.join(argv)})")
    for _, argv, label in stages[len(results):]:
        summary.append(f"  SKIP {label:<30} not run (stopped earlier)")
    summary += _write_report(args, stages, results, run_dir, started, stamp)
    text = "\n".join(summary)
    print(f"\n{text}")

    log_dir = daily_report.report_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / f"{stamp}.log").write_text(text + "\n", encoding="utf-8")

    failed = [r for r in results if r[2] != 0]
    return 1 if failed or len(results) < len(stages) else 0


def _environment(args) -> str:
    try:
        return fff_config.environment(fff_config.load())
    except Exception:
        return getattr(args, "env", None) or "default"


def _write_report(args, stages, results, run_dir: Path, started: datetime, stamp: str) -> list[str]:
    """Build the daily report from what the stages recorded; returns lines for the stage list.
    A report that can't be built is reported, never a reason to fail the run."""
    lines = []
    try:
        stage_rows = []
        for i, (key, argv, label) in enumerate(stages, 1):
            ran = results[i - 1] if i <= len(results) else None
            stage_rows.append({
                "key": f"{i:02d}", "label": label, "command": f"fff {' '.join(_global_args(args) + argv)}",
                "code": ran[2] if ran else None, "secs": ran[3] if ran else 0,
                "status": "not run" if ran is None else ("ok" if ran[2] == 0 else "failed")})
        settings = daily_report.settings()
        report = daily_report.collect(run_dir, stage_rows, started, datetime.now(), _environment(args))
        html_path = daily_report.write(report, stamp)
        lines.append(f"Report: {html_path}")
        shutil.rmtree(run_dir, ignore_errors=True)
        removed = daily_report.prune(settings["keep_days"])
        if removed:
            lines.append(f"Deleted {len(removed)} report file(s) older than {settings['keep_days']} days")
        if settings["email"].get("enabled"):
            lines.append(f"Email: {daily_report.email_report(report, html_path)}")
    except Exception as exc:
        lines.append(f"Report could not be written: {type(exc).__name__}: {exc}")
    return lines


def email_test(args) -> int:
    """Email the newest daily report now, whatever daily_report.email.enabled says (to check the settings)."""
    reports = daily_report.list_reports()
    if not reports:
        print("No daily report yet: run 'fff daily' first.")
        return 1
    newest = reports[0]
    result = daily_report.email_report(daily_report.load(newest), newest.with_suffix(".html"), force=True)
    print(f"{newest.stem}: {result}")
    return 0 if result.startswith("sent") else 1
