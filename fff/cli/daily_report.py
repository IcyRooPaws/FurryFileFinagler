"""The report ``fff daily`` writes when it finishes: what every stage did, in one place.

Each stage records its file operations, warnings, errors and numbers while it runs
(``fff.common.run_report``). When the run ends, ``fff daily`` merges them into
``logs/daily/<started>.json`` (the data) and ``logs/daily/<started>.html`` (the report, opened
from the FFF Manager's Daily reports tool), next to the existing ``<started>.log`` stage list.
Reports older than ``daily_report.keep_days`` are deleted. If ``daily_report.email.enabled``,
the report is also emailed.

``daily_report.sections`` chooses what the report file shows; ``daily_report.email.sections``
what the email shows. Everything is shown unless switched off. The SMTP password goes in
secrets.yaml as ``daily_report.email.password``. The Settings tool's Email tab
(``fff.gui.setup_ui``) edits all of it.
"""
from __future__ import annotations

import html
import json
import logging
import re
import shutil
import smtplib
import ssl
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

from fff.common import config as fff_config
from fff.common import paths

logger = logging.getLogger(__name__)

# Report sections, in report order: key -> heading.
SECTIONS = {
    "stages": "Stages",
    "errors": "Errors",
    "warnings": "Warnings",
    "counts": "Numbers reported",
    "file_summary": "Files per folder",
    "moves": "Files moved",
    "copies": "Files copied",
    "renames": "Files renamed",
    "deletes": "Files and folders deleted",
    "items": "Downloads, favorites and other items",
}
FILE_SECTION = {"move": "moves", "copy": "copies", "rename": "renames", "delete": "deletes",
                "delete folder": "deletes", "remove folder": "deletes", "recycle": "deletes"}
OP_LABEL = {"move": "Moved", "copy": "Copied", "rename": "Renamed", "delete": "Deleted",
            "delete folder": "Deleted folder", "remove folder": "Removed empty folder",
            "recycle": "Sent to Recycle Bin"}
_ALL = {key: True for key in SECTIONS}
DEFAULTS = {
    "keep_days": 30,
    "sections": dict(_ALL),
    "email": {
        "enabled": False,
        "when": "always",            # always | problems (a stage failed, or anything logged an error)
        "to": [],
        "from": "",
        "smtp_host": "",
        "smtp_port": 587,
        "security": "starttls",      # starttls | ssl | none
        "username": "",
        "password": None,            # secrets.yaml: daily_report.email.password
        "subject": "FFF daily {date}: {headline}",
        "attach_report": False,      # attach the full report file (its own sections) to the email
        "sections": dict(_ALL),
    },
}
STAMP = re.compile(r"^(\d{8}_\d{6})")
SUBSTEP = " › "        # fff.common.run_report joins nested steps with this
SUMMARY_LINES = 25     # numbers per stage in the plain-text summary


def settings() -> dict:
    try:
        configured = fff_config.load().get("daily_report") or {}
    except fff_config.ConfigError:
        configured = {}
    return fff_config.deep_merge(DEFAULTS, configured)


def report_dir() -> Path:
    return paths.LOG_DIR / "daily"


# --- collecting ---------------------------------------------------------------------------

def _read_events(run_dir: Path, stage_key: str) -> list[dict]:
    events = []
    for file in sorted(run_dir.glob(f"{stage_key}_*.jsonl")):
        with open(file, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue  # a line cut short by a crash
    events.sort(key=lambda e: e.get("t", ""))  # stable: each process's own order is kept
    return events


def collect(run_dir: Path, stages: list[dict], started: datetime, finished: datetime,
            environment: str) -> dict:
    """The report data: ``stages`` (key, label, command, code, secs, status) plus what each recorded."""
    import fff

    out = []
    for stage in stages:
        events = _read_events(run_dir, stage["key"]) if stage["status"] != "not run" else []
        counts: dict[tuple[str, str], int] = defaultdict(int)
        values: dict[tuple[str, str], object] = {}
        items: dict[str, list] = defaultdict(list)
        files, logs = [], []
        for e in events:
            kind = e.get("type")
            if kind == "count":
                counts[(e.get("step", ""), e["name"])] += e.get("n", 0)
            elif kind == "value":
                values[(e.get("step", ""), e["name"])] = e.get("value")
            elif kind == "item":
                items[e["kind"]].append({"t": e.get("t"), "step": e.get("step", ""), **(e.get("fields") or {})})
            elif kind == "file":
                files.append(e)
            elif kind == "log":
                logs.append(e)
        out.append({
            **stage,
            "counts": [{"step": s, "name": n, "n": v} for (s, n), v in counts.items()],
            "values": [{"step": s, "name": n, "value": v} for (s, n), v in values.items()],
            "items": dict(items),
            "files": files,
            "logs": logs,
        })
    return {"started": started.isoformat(timespec="seconds"), "finished": finished.isoformat(timespec="seconds"),
            "environment": environment, "version": fff.__version__, "stages": out}


# --- summarizing --------------------------------------------------------------------------

def file_totals(stage: dict) -> Counter:
    """Successful file operations by op, plus 'failed'."""
    totals = Counter()
    for e in stage.get("files", []):
        totals[e["op"] if e.get("ok") else "failed"] += 1
    return totals


def log_totals(stage: dict) -> Counter:
    return Counter("errors" if e["level"] in ("ERROR", "CRITICAL") else "warnings" for e in stage.get("logs", []))


def totals(report: dict) -> Counter:
    total = Counter()
    for stage in report["stages"]:
        total.update(file_totals(stage))
        total.update(log_totals(stage))
        total["stages"] += 1
        total["stages_ok"] += stage["status"] == "ok"
    return total


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}" if n == 1 else f"{n:,} {word}s"


def stage_headline(stage: dict) -> str:
    f, logs = file_totals(stage), log_totals(stage)
    parts = [f"{f[op]:,} {OP_LABEL[op].lower()}" for op in OP_LABEL if f[op]]
    if f["failed"]:
        parts.append(f"{f['failed']:,} failed file operations")
    if logs["errors"]:
        parts.append(_plural(logs["errors"], "error"))
    if logs["warnings"]:
        parts.append(_plural(logs["warnings"], "warning"))
    return ", ".join(parts) or "no file changes"


def headline(report: dict) -> str:
    t = totals(report)
    ok = t["stages_ok"] == t["stages"]
    parts = [f"{t['stages_ok']}/{t['stages']} stages OK" if ok else f"{t['stages'] - t['stages_ok']} of {t['stages']} stages FAILED"]
    moved = t["move"] + t["rename"]
    if moved:
        parts.append(f"{moved:,} files moved or renamed")
    if t["delete"] + t["recycle"]:
        parts.append(f"{t['delete'] + t['recycle']:,} deleted")
    if t["errors"]:
        parts.append(_plural(t["errors"], "error"))
    return ", ".join(parts)


def has_problems(report: dict) -> bool:
    t = totals(report)
    return t["stages_ok"] != t["stages"] or bool(t["errors"]) or bool(t["failed"])


def summary_text(report: dict) -> str:
    """A plain-text summary (the email's text part, the Manager's summary pane)."""
    started = datetime.fromisoformat(report["started"])
    lines = [f"FFF daily {started:%Y-%m-%d %H:%M} ({report['environment']}): {headline(report)}", ""]
    for stage in report["stages"]:
        status = {"ok": "OK  ", "failed": "FAIL", "not run": "SKIP"}[stage["status"]]
        when = f"{stage['secs'] / 60:5.1f} min" if stage["status"] != "not run" else "not run"
        lines.append(f"{status} {stage['label']:<30} {when}  {stage_headline(stage)}")
    for stage in report["stages"]:
        # Only numbers of the stage and its top-level steps: per-rule detail is in the full report.
        top = [c for c in stage["counts"] if SUBSTEP not in c["step"]]
        reported = [f"    {_step_label(c['step'])}{c['name']}: {c['n']:,}" for c in top]
        reported += [f"    {_step_label(v['step'])}{v['name']}: {v['value']}" for v in stage["values"]
                     if SUBSTEP not in v["step"]]
        reported += [f"    {kind}: {len(rows):,}" for kind, rows in stage["items"].items()]
        hidden = len(stage["counts"]) - len(top)
        if len(reported) > SUMMARY_LINES:
            hidden += len(reported) - SUMMARY_LINES
            reported = reported[:SUMMARY_LINES]
        if hidden:
            reported.append(f"    ... {hidden:,} more numbers in the full report")
        problems = [f"    {e['level']}: {e['message'].splitlines()[0]}" for e in stage["logs"]
                    if e["level"] in ("ERROR", "CRITICAL")]
        if reported or problems:
            lines += ["", f"{stage['label']}:"] + reported + problems[:20]
            if len(problems) > 20:
                lines.append(f"    ... and {len(problems) - 20} more errors")
    return "\n".join(lines) + "\n"


def _step_label(step: str) -> str:
    return f"{step} › " if step else ""


# --- HTML -----------------------------------------------------------------------------------

CSS = """
body{font-family:Segoe UI,Arial,sans-serif;color:#1d2330;background:#f5f6f8;margin:0;padding:24px;font-size:14px}
main{max-width:1200px;margin:0 auto}
h1{font-size:22px;margin:0 0 4px}h2{font-size:18px;margin:28px 0 8px}h3{font-size:15px;margin:18px 0 6px}
.muted{color:#5d6675}.banner{padding:12px 16px;border-radius:8px;margin:14px 0;font-weight:600}
.ok{background:#e3f4e8;color:#185c2d}.bad{background:#fbe5e3;color:#8a1f15}.warn{background:#fdf2d8;color:#7a5300}
table{border-collapse:collapse;width:100%;background:#fff;margin:4px 0 10px}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid #e3e6eb;vertical-align:top}
th{background:#eef0f4;font-weight:600}td.n{text-align:right;white-space:nowrap}
td.path{font-family:Consolas,monospace;font-size:12px;word-break:break-all}
.stage{background:#fff;border:1px solid #dfe2e8;border-radius:8px;padding:4px 16px 12px;margin:14px 0}
details{margin:6px 0}summary{cursor:pointer;font-weight:600}
pre{white-space:pre-wrap;font-size:12px;margin:2px 0;font-family:Consolas,monospace}
.fail{color:#8a1f15;font-weight:600}
"""


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def _table(headers: list[str], rows: list[list], classes: list[str] | None = None) -> str:
    classes = classes or [""] * len(headers)
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f'<td class="{c}">{cell}</td>' for cell, c in zip(row, classes)) + "</tr>"
                   for row in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


def _folded(title: str, inner: str, n: int, open_up_to: int = 25) -> str:
    return f"<details{' open' if n <= open_up_to else ''}><summary>{_e(title)} ({n:,})</summary>{inner}</details>"


def _grouped_logs(logs: list[dict]) -> list[list]:
    """Identical messages once, with how often and when first seen."""
    seen: dict[tuple, list] = {}
    for e in logs:
        key = (e.get("step", ""), e["message"])
        if key in seen:
            seen[key][0] += 1
        else:
            seen[key] = [1, e]
    rows = []
    for (step, message), (n, e) in seen.items():
        rows.append([_e(e.get("t")), _e(step), f"<pre>{_e(message)}</pre>", f"{n:,}×" if n > 1 else ""])
    return rows


def _log_section(report: dict, levels: tuple[str, ...], heading: str) -> str:
    parts = []
    for stage in report["stages"]:
        logs = [e for e in stage["logs"] if e["level"] in levels]
        if logs:
            parts.append(f"<h3>{_e(stage['label'])}</h3>"
                         + _folded(heading, _table(["Time", "Step", "Message", "Repeats"], _grouped_logs(logs)),
                                   len(logs), open_up_to=50))
    return "".join(parts) or '<p class="muted">None.</p>'


def _file_rows(files: list[dict]) -> list[list]:
    rows = []
    for e in files:
        result = "OK" if e.get("ok") else f'<span class="fail">{_e(e.get("error"))}</span>'
        rows.append([_e(e.get("t")), _e(OP_LABEL.get(e["op"], e["op"])), _e(e.get("step")),
                     _e(e.get("src")), _e(e.get("dst", "")), result])
    return rows


def _folder_summary(files: list[dict]) -> str:
    groups = Counter()
    for e in files:
        if not e.get("ok"):
            groups[("Failed: " + OP_LABEL.get(e["op"], e["op"]).lower(), str(Path(e["src"]).parent))] += 1
            continue
        target = e.get("dst") if e["op"] in ("move", "copy") else e["src"]
        groups[(OP_LABEL.get(e["op"], e["op"]), str(Path(target).parent))] += 1
    rows = [[_e(op), _e(folder), f"{n:,}"] for (op, folder), n in sorted(groups.items(), key=lambda g: (-g[1], g[0]))]
    return _table(["What", "Folder (destination for moves and copies)", "Files"], rows, ["", "path", "n"])


def _stage_section(stage: dict, sections: dict) -> str:
    parts = []
    if sections.get("counts") and (stage["counts"] or stage["values"]):
        rows = [[_e(c["step"]), _e(c["name"]), f"{c['n']:,}"] for c in stage["counts"]]
        rows += [[_e(v["step"]), _e(v["name"]), _e(v["value"])] for v in stage["values"]]
        parts.append(f"<h3>{SECTIONS['counts']}</h3>"
                     + _folded("Numbers", _table(["Step", "What", "Number"], rows, ["", "", "n"]), len(rows), 40))
    files = stage["files"]
    if sections.get("file_summary") and files:
        parts.append(f"<h3>{SECTIONS['file_summary']}</h3>" + _folder_summary(files))
    for key in ("moves", "copies", "renames", "deletes"):
        chosen = [e for e in files if FILE_SECTION.get(e["op"]) == key]
        if sections.get(key) and chosen:
            table = _table(["Time", "What", "Step", "From", "To", "Result"], _file_rows(chosen),
                           ["", "", "", "path", "path", ""])
            parts.append(_folded(SECTIONS[key], table, len(chosen)))
    if sections.get("items"):
        for kind, rows in stage["items"].items():
            columns = [c for c in dict.fromkeys(k for row in rows for k in row) if c not in ("t", "step")]
            show_step = any(row.get("step") for row in rows)
            headers = ["Time"] + (["Step"] if show_step else []) + columns
            table_rows = [[_e(r.get("t"))] + ([_e(r.get("step"))] if show_step else [])
                          + [_e(r.get(c, "")) for c in columns] for r in rows]
            parts.append(_folded(kind, _table(headers, table_rows), len(rows)))
    return "".join(parts)


def render_html(report: dict, sections: dict | None = None) -> str:
    sections = {**_ALL, **(sections or {})}
    started, finished = datetime.fromisoformat(report["started"]), datetime.fromisoformat(report["finished"])
    t = totals(report)
    tone = "bad" if t["stages_ok"] != t["stages"] else ("warn" if t["errors"] or t["failed"] else "ok")
    out = [f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>FFF daily {started:%Y-%m-%d}</title>"
           f"<style>{CSS}</style></head><body><main>",
           f"<h1>FFF daily report, {started:%A %d %B %Y}</h1>",
           f"<div class='muted'>{started:%H:%M}–{finished:%H:%M} ({(finished - started).total_seconds() / 60:.0f} min), "
           f"environment {_e(report['environment'])}, FFF {_e(report['version'])}</div>",
           f"<div class='banner {tone}'>{_e(headline(report))}</div>"]

    if sections["stages"]:
        rows = []
        for s in report["stages"]:
            status = {"ok": "OK", "failed": f'<span class="fail">FAILED (exit {s["code"]})</span>',
                      "not run": "Not run"}[s["status"]]
            secs = f"{s['secs'] / 60:.1f} min" if s["status"] != "not run" else ""
            rows.append([_e(s["label"]), status, secs, _e(stage_headline(s)), f"<pre>{_e(s['command'])}</pre>"])
        out.append(f"<h2>{SECTIONS['stages']}</h2>" + _table(["Stage", "Result", "Time", "Summary", "Command"], rows,
                                                              ["", "", "n", "", ""]))
    if sections["errors"]:
        out.append(f"<h2>{SECTIONS['errors']}</h2>" + _log_section(report, ("ERROR", "CRITICAL"), "Errors"))
    if sections["warnings"]:
        out.append(f"<h2>{SECTIONS['warnings']}</h2>" + _log_section(report, ("WARNING",), "Warnings"))

    detail_keys = ("counts", "file_summary", "moves", "copies", "renames", "deletes", "items")
    if any(sections[k] for k in detail_keys):
        out.append("<h2>What each stage did</h2>")
        for stage in report["stages"]:
            if stage["status"] == "not run":
                continue
            inner = _stage_section(stage, sections) or '<p class="muted">Nothing recorded.</p>'
            out.append(f"<div class='stage'><h3>{_e(stage['label'])}</h3>{inner}</div>")
    out.append("</main></body></html>")
    return "".join(out)


# --- files ----------------------------------------------------------------------------------

def write(report: dict, stamp: str) -> Path:
    """Write ``<stamp>.json`` and ``<stamp>.html``; returns the HTML path."""
    directory = report_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{stamp}.json").write_text(json.dumps(report, ensure_ascii=False, default=str), encoding="utf-8")
    path = directory / f"{stamp}.html"
    path.write_text(render_html(report, settings()["sections"]), encoding="utf-8")
    return path


def list_reports() -> list[Path]:
    """Report data files, newest first."""
    directory = report_dir()
    return sorted(directory.glob("*.json"), reverse=True) if directory.is_dir() else []


def load(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def prune(keep_days, now: datetime | None = None) -> list[Path]:
    """Delete reports, stage lists and leftover recordings older than ``keep_days`` (0/None: keep all)."""
    if not keep_days:
        return []
    cutoff = (now or datetime.now()) - timedelta(days=float(keep_days))
    removed = []
    directory = report_dir()
    if not directory.is_dir():
        return removed
    for path in directory.iterdir():
        match = STAMP.match(path.name)
        if not match:
            continue
        try:
            when = datetime.strptime(match.group(1), "%Y%m%d_%H%M%S")
        except ValueError:
            continue
        if when >= cutoff:
            continue
        try:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
            removed.append(path)
        except OSError as exc:
            logger.warning(f"Could not delete old daily report {path}: {exc}")
    return removed


# --- email ----------------------------------------------------------------------------------

def should_email(report: dict, email: dict) -> bool:
    if not email.get("enabled"):
        return False
    return email.get("when", "always") != "problems" or has_problems(report)


def recipients(email: dict) -> list[str]:
    """``to`` as a list: a YAML list, or one string of addresses separated by commas or semicolons."""
    to = email.get("to") or []
    if isinstance(to, str):
        to = re.split(r"[,;\s]+", to)
    return [str(address).strip() for address in to if str(address).strip()]


def _new_message(email: dict) -> tuple[EmailMessage, list[str]]:
    to = recipients(email)
    if not to or not email.get("smtp_host"):
        raise ValueError("daily_report.email needs 'to' and 'smtp_host'")
    msg = EmailMessage()
    msg["From"] = email.get("from") or email.get("username") or to[0]
    msg["To"] = ", ".join(to)
    return msg, to


def build_email(report: dict, email: dict, report_path: Path | None = None) -> EmailMessage:
    msg, _to = _new_message(email)
    started = datetime.fromisoformat(report["started"])
    msg["Subject"] = str(email.get("subject") or DEFAULTS["email"]["subject"]).format(
        date=f"{started:%Y-%m-%d}", headline=headline(report), environment=report["environment"])
    msg.set_content(summary_text(report))
    msg.add_alternative(render_html(report, email.get("sections")), subtype="html")
    if email.get("attach_report") and report_path and Path(report_path).exists():
        msg.add_attachment(Path(report_path).read_bytes(), maintype="text", subtype="html",
                           filename=Path(report_path).name)
    return msg


def build_test_email(email: dict) -> EmailMessage:
    """A short message to check the settings before 'fff daily' has written a report."""
    msg, _to = _new_message(email)
    msg["Subject"] = "FFF daily: test email"
    msg.set_content("This is a test from FurryFileFinagler. The email settings work.\n\n"
                    "Once 'fff daily' has run, the test sends its newest report instead.")
    return msg


def send_email(msg: EmailMessage, email: dict, smtp_factory=None) -> None:
    host, port = email["smtp_host"], int(email.get("smtp_port") or 587)
    security = str(email.get("security") or "starttls").lower()
    context = ssl.create_default_context()
    if smtp_factory is None:
        smtp_factory = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
    kwargs = {"context": context} if security == "ssl" else {}
    with smtp_factory(host, port, timeout=60, **kwargs) as smtp:
        if security == "starttls":
            smtp.starttls(context=context)
        if email.get("username"):
            smtp.login(email["username"], email.get("password") or "")
        smtp.send_message(msg)


def _send(build, email: dict, smtp_factory) -> str:
    try:
        send_email(build(), email, smtp_factory)
    except Exception as exc:
        logger.error(f"Daily report email failed: {exc}")
        return f"FAILED: {exc}"
    return f"sent to {', '.join(recipients(email))}"


def email_report(report: dict, report_path: Path | None, *, force: bool = False, smtp_factory=None,
                 email: dict | None = None) -> str:
    """Email the report if configured (``force``: whatever ``enabled``/``when`` say). Returns what happened.

    ``email``: these settings instead of ``daily_report.email`` from the config."""
    email = settings()["email"] if email is None else email
    if not force and not should_email(report, email):
        return "not sent (daily_report.email is off)" if not email.get("enabled") else "not sent (no problems)"
    return _send(lambda: build_email(report, email, report_path), email, smtp_factory)


def send_test(email: dict | None = None, smtp_factory=None) -> str:
    """Email the newest report now, whatever ``enabled``/``when`` say, to check the settings.

    Before the first report there is nothing to send, so a short test message goes instead.
    Returns what happened ("sent to ..." or "FAILED: ...")."""
    email = settings()["email"] if email is None else email
    reports = list_reports()
    if reports:
        newest = reports[0]
        return f"{newest.stem}: " + email_report(load(newest), newest.with_suffix(".html"), force=True,
                                                  smtp_factory=smtp_factory, email=email)
    return "test message: " + _send(lambda: build_test_email(email), email, smtp_factory)
