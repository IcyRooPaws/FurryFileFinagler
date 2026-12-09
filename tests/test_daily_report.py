"""The daily report: stages record what they did (fff.common.run_report), fff daily merges it."""
import json
import os
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from fff.cli import daily, daily_report
from fff.cli.app import build_parser
from fff.common import paths, run_report


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    from fff.common import backup

    monkeypatch.setattr(backup, "settings", lambda: backup.DEFAULTS | {"in_daily": False})
    monkeypatch.setattr(paths, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(paths, "LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(daily_report, "settings", lambda: daily_report.DEFAULTS)
    monkeypatch.setattr(run_report._ignored_roots, "cache", None, raising=False)
    for name in (run_report.ENV_DIR, run_report.ENV_STAGE):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def events(run_dir):
    return [json.loads(line) for f in sorted(run_dir.glob("*.jsonl")) for line in f.read_text("utf-8").splitlines()]


# --- recording inside a stage process ---------------------------------------------------------

STAGE_SCRIPT = textwrap.dedent("""
    import logging, os, shutil, sys
    from pathlib import Path
    import fff
    from fff.common import run_report

    media = Path(sys.argv[1])
    (media / "inbox").mkdir(); (media / "sorted").mkdir()
    for name in ("a.png", "b.png", "c.png"):
        (media / "inbox" / name).write_text("x")
    with run_report.step("Tag sorting"):
        shutil.move(str(media / "inbox" / "a.png"), str(media / "sorted"))   # into a folder
        os.rename(media / "inbox" / "b.png", media / "inbox" / "b2.png")    # same folder: a rename
        run_report.count("Files moved by rule 1", 2)
    os.remove(media / "inbox" / "c.png")
    shutil.rmtree(media / "inbox")                                         # one entry, not one per file
    try:
        shutil.move(str(media / "missing.png"), str(media / "sorted"))
    except OSError:
        pass
    run_report.item("Downloaded", post_id=123, path="x.png")
    run_report.value("Tracked sources", 25423)
    logging.getLogger("fff.test").error("Error in tag rule 16: boom")
    logging.getLogger("fff.test").warning("a warning")
    logging.getLogger("fff.test").info("not recorded")
""")


def test_a_stage_process_records_file_operations_logs_and_numbers(tmp_path):
    run_dir, media, temp = tmp_path / "run", tmp_path / "media", tmp_path / "systemp"
    media.mkdir()
    temp.mkdir()
    # tmp_path is under the system temp folder, which the recorder leaves out: give the child another one
    env = {**os.environ, run_report.ENV_DIR: str(run_dir), run_report.ENV_STAGE: "03",
           "TMP": str(temp), "TEMP": str(temp), "TMPDIR": str(temp)}
    subprocess.run([sys.executable, "-c", STAGE_SCRIPT, str(media)], env=env, check=True, cwd=paths.ROOT,
                   timeout=60)

    recorded = events(run_dir)
    assert all(f.name.startswith("03_") for f in run_dir.glob("*.jsonl"))
    files = [(e["op"], os.path.basename(e["src"]), os.path.basename(e.get("dst", "")), e["ok"], e["step"])
             for e in recorded if e["type"] == "file"]
    assert files == [
        ("move", "a.png", "a.png", True, "Tag sorting"),
        ("rename", "b.png", "b2.png", True, "Tag sorting"),
        ("delete", "c.png", "", True, ""),
        ("delete folder", "inbox", "", True, ""),
        ("move", "missing.png", "missing.png", False, ""),
    ]
    move = next(e for e in recorded if e["type"] == "file")
    assert move["dst"] == str(media / "sorted" / "a.png")
    assert [(e["level"], e["message"]) for e in recorded if e["type"] == "log"] == [
        ("ERROR", "Error in tag rule 16: boom"), ("WARNING", "a warning")]
    assert {"type": "count", "name": "Files moved by rule 1", "n": 2, "step": "Tag sorting"}.items() <= next(
        e for e in recorded if e["type"] == "count").items()
    assert next(e for e in recorded if e["type"] == "item")["fields"] == {"post_id": 123, "path": "x.png"}


def test_nothing_is_recorded_without_fff_daily(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in (run_report.ENV_DIR, run_report.ENV_STAGE)}
    script = "import fff, shutil; from fff.common import run_report; print(run_report._installed)"
    out = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True,
                         cwd=paths.ROOT, timeout=60).stdout
    assert out.strip() == "False"


def test_reporting_calls_do_nothing_outside_a_stage(tmp_path):
    run_report.count("x")
    run_report.item("Downloaded", post_id=1)
    with run_report.step("s"):
        run_report.value("v", 1)
    assert not list(tmp_path.rglob("*.jsonl"))


def test_toolkit_files_are_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(run_report.tempfile, "tempdir", str(tmp_path / "systemp"))
    monkeypatch.setattr(run_report._ignored_roots, "cache", None, raising=False)
    assert run_report._ignored(run_report._norm(tmp_path / "cache" / "e621" / "page.json"))
    assert run_report._ignored(run_report._norm(paths.LOG_DIR / "sorter" / "x.log"))
    assert run_report._ignored(run_report._norm(tmp_path / "systemp" / "tmpab12.part"))
    assert not run_report._ignored(run_report._norm(tmp_path / "media" / "a.png"))


# --- fff daily merging it into a report -----------------------------------------------------

class RecordingRunner:
    """Stands in for the stage processes: writes what each stage would have recorded."""

    def __init__(self, per_stage, codes=None):
        self.per_stage, self.codes, self.calls = per_stage, list(codes or []), []

    def __call__(self, cmd):
        self.calls.append(cmd)
        stage = os.environ[run_report.ENV_STAGE]
        run_dir = paths.LOG_DIR / "daily"
        assert os.environ[run_report.ENV_DIR].startswith(str(run_dir))
        out = os.path.join(os.environ[run_report.ENV_DIR], f"{stage}_1.jsonl")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "a", encoding="utf-8") as f:
            for e in self.per_stage.get(len(self.calls), []):
                f.write(json.dumps({"t": "00:01:00", "step": "", **e}) + "\n")
        return SimpleNamespace(returncode=self.codes.pop(0) if self.codes else 0)


SORT_EVENTS = [
    {"type": "file", "op": "move", "src": "D:/Inbox/a.png", "dst": "D:/NSFW/a.png", "ok": True, "step": "Tag sorting"},
    {"type": "file", "op": "move", "src": "D:/Inbox/b.png", "dst": "D:/NSFW/b.png", "ok": True},
    {"type": "file", "op": "rename", "src": "D:/NSFW/c.png", "dst": "D:/NSFW/c2.png", "ok": True},
    {"type": "file", "op": "delete", "src": "D:/Dupes/d.png", "ok": False, "error": "PermissionError: busy"},
    {"type": "log", "level": "ERROR", "logger": "fff.sorter", "message": "Error in tag rule 16: boom"},
    {"type": "log", "level": "ERROR", "logger": "fff.sorter", "message": "Error in tag rule 16: boom"},
    {"type": "log", "level": "WARNING", "logger": "fff.sorter", "message": "slow <disk>"},
    {"type": "count", "name": "Files moved by tag rules", "n": 2, "step": "Tag sorting"},
    {"type": "item", "kind": "Downloaded", "fields": {"post_id": 5, "path": "D:/x.png"}},
]


def parse(*argv):
    return build_parser().parse_args(list(argv))


def run_daily(runner, *argv):
    return daily.run(parse("daily", "--skip-fluffle", "--skip-e621", "--skip-ai", "--skip-fa-sync", *argv),
                     runner=runner)


def test_daily_writes_a_report_of_what_every_stage_did():
    run = RecordingRunner({1: SORT_EVENTS}, codes=[0, 1])
    assert run_daily(run) == 1
    directory = paths.LOG_DIR / "daily"
    [data] = directory.glob("*.json")
    report = daily_report.load(data)
    first, second = report["stages"]
    assert (first["label"], first["status"], second["status"]) == ("Library workflow (1st)", "ok", "failed")
    assert len(first["files"]) == 4 and len(first["logs"]) == 3
    assert first["counts"] == [{"step": "Tag sorting", "name": "Files moved by tag rules", "n": 2}]
    assert first["items"]["Downloaded"][0]["post_id"] == 5
    assert daily_report.stage_headline(first) == "2 moved, 1 renamed, 1 failed file operations, 2 errors, 1 warning"
    assert daily_report.headline(report).startswith("1 of 2 stages FAILED, 3 files moved or renamed")

    page = data.with_suffix(".html").read_text("utf-8")
    assert "Error in tag rule 16: boom" in page and "2×" in page      # repeats shown once
    assert "slow &lt;disk&gt;" in page                                 # escaped
    assert "D:/Inbox/a.png" in page and "PermissionError: busy" in page
    assert not list(directory.glob("*.run"))                           # recordings merged, then removed
    stage_list = data.with_suffix(".log").read_text("utf-8")
    assert "FAIL Library workflow (2nd)" in stage_list and "Report: " in stage_list


def test_switched_off_sections_are_left_out():
    run = RecordingRunner({1: SORT_EVENTS})
    run_daily(run)
    report = daily_report.load(next((paths.LOG_DIR / "daily").glob("*.json")))
    page = daily_report.render_html(report, {"moves": False, "warnings": False, "errors": False})
    assert "<summary>Files moved (" not in page and "D:/Inbox/a.png" not in page
    assert "slow &lt;disk&gt;" not in page and "Error in tag rule 16" not in page
    assert "<summary>Files renamed (" in page


def test_stages_not_run_are_listed():
    run = RecordingRunner({}, codes=[3])
    assert run_daily(run, "--stop-on-error") == 1
    report = daily_report.load(next((paths.LOG_DIR / "daily").glob("*.json")))
    assert [s["status"] for s in report["stages"]] == ["failed", "not run"]


def test_old_reports_are_deleted(isolated):
    directory = paths.LOG_DIR / "daily"
    directory.mkdir(parents=True)
    now = datetime(2026, 12, 7, 0, 0)
    old, recent = (now - timedelta(days=31)).strftime("%Y%m%d_%H%M%S"), (now - timedelta(days=2)).strftime("%Y%m%d_%H%M%S")
    for stamp in (old, recent):
        for ext in (".log", ".json", ".html"):
            (directory / f"{stamp}{ext}").write_text("x")
    (directory / f"{old}.run").mkdir()
    (directory / "notes.txt").write_text("not a report")
    removed = daily_report.prune(30, now=now)
    assert sorted(p.name for p in removed) == sorted([f"{old}.html", f"{old}.json", f"{old}.log", f"{old}.run"])
    assert sorted(p.name for p in directory.iterdir()) == sorted(
        [f"{recent}.html", f"{recent}.json", f"{recent}.log", "notes.txt"])
    assert daily_report.prune(0, now=now) == []


# --- email --------------------------------------------------------------------------------

class FakeSMTP:
    sent = []

    def __init__(self, host, port, timeout=None, **kwargs):
        self.host, self.port, self.log = host, port, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.log.append("starttls")

    def login(self, user, password):
        self.log.append(("login", user, password))

    def send_message(self, msg):
        FakeSMTP.sent.append((self, msg))


EMAIL = {**daily_report.DEFAULTS["email"], "enabled": True, "to": ["me@example.com"], "smtp_host": "smtp.example.com",
         "username": "me@example.com", "password": "pw"}


def _report():
    run_daily(RecordingRunner({1: SORT_EVENTS}))
    path = next((paths.LOG_DIR / "daily").glob("*.json"))
    return daily_report.load(path), path.with_suffix(".html")


def test_email_is_off_by_default():
    report, html_path = _report()
    assert daily_report.DEFAULTS["email"]["enabled"] is False
    assert daily_report.email_report(report, html_path, smtp_factory=FakeSMTP).startswith("not sent")


def test_email_sends_the_report_with_its_own_sections(monkeypatch):
    FakeSMTP.sent = []
    report, html_path = _report()
    email = {**EMAIL, "sections": {**daily_report._ALL, "moves": False}, "attach_report": True}
    monkeypatch.setattr(daily_report, "settings", lambda: {**daily_report.DEFAULTS, "email": email})
    assert daily_report.email_report(report, html_path, smtp_factory=FakeSMTP) == "sent to me@example.com"
    [(smtp, msg)] = FakeSMTP.sent
    assert smtp.log == ["starttls", ("login", "me@example.com", "pw")]
    assert msg["To"] == "me@example.com" and "stages FAILED" not in msg["Subject"]
    assert msg["Subject"].startswith("FFF daily ") and "3 files moved or renamed" in msg["Subject"]
    parts = {p.get_content_type(): p for p in msg.walk()}
    assert "Error in tag rule 16" in parts["text/plain"].get_content()
    body = [p for p in msg.walk() if p.get_content_type() == "text/html" and not p.get_filename()][0].get_content()
    assert "<summary>Files moved (" not in body and "<summary>Files renamed (" in body
    assert any(p.get_filename() == html_path.name for p in msg.walk())


def test_email_only_on_problems(monkeypatch):
    report, html_path = _report()
    quiet = {**report, "stages": [{**s, "logs": [], "files": [f for f in s["files"] if f["ok"]]}
                                  for s in report["stages"]]}
    assert not daily_report.should_email(quiet, {**EMAIL, "when": "problems"})
    assert daily_report.should_email(report, {**EMAIL, "when": "problems"})
    assert daily_report.should_email(quiet, EMAIL)


def test_email_failure_is_reported_not_raised(monkeypatch):
    report, html_path = _report()
    monkeypatch.setattr(daily_report, "settings", lambda: {**daily_report.DEFAULTS, "email": EMAIL})

    def broken(*a, **k):
        raise OSError("connection refused")
    assert daily_report.email_report(report, html_path, smtp_factory=broken) == "FAILED: connection refused"


def test_email_test_sends_the_newest_report(monkeypatch, capsys):
    FakeSMTP.sent = []
    _report()
    monkeypatch.setattr(daily_report, "settings", lambda: {**daily_report.DEFAULTS, "email": {**EMAIL, "enabled": False}})
    monkeypatch.setattr(daily_report.smtplib, "SMTP", FakeSMTP)
    assert daily.run(parse("daily", "--email-test")) == 0
    assert len(FakeSMTP.sent) == 1 and "sent to me@example.com" in capsys.readouterr().out


def test_email_test_before_any_report_sends_a_test_message(monkeypatch, capsys):
    FakeSMTP.sent = []
    monkeypatch.setattr(daily_report, "settings", lambda: {**daily_report.DEFAULTS, "email": {**EMAIL, "enabled": False}})
    monkeypatch.setattr(daily_report.smtplib, "SMTP", FakeSMTP)
    assert daily_report.list_reports() == []
    assert daily.run(parse("daily", "--email-test")) == 0
    [(_smtp, msg)] = FakeSMTP.sent
    assert msg["Subject"] == "FFF daily: test email"
    assert "test message: sent to me@example.com" in capsys.readouterr().out


def test_email_test_fails_without_a_server(monkeypatch, capsys):
    monkeypatch.setattr(daily_report, "settings", lambda: {**daily_report.DEFAULTS, "email": {**EMAIL, "smtp_host": ""}})
    assert daily.run(parse("daily", "--email-test")) == 1
    assert "FAILED" in capsys.readouterr().out


def test_recipients_accepts_a_list_or_one_string():
    assert daily_report.recipients({"to": "a@x.com, b@x.com;c@x.com"}) == ["a@x.com", "b@x.com", "c@x.com"]
    assert daily_report.recipients({"to": ["a@x.com", " "]}) == ["a@x.com"]
    assert daily_report.recipients({}) == []


# --- the Manager's Daily reports tool -----------------------------------------------------------

def test_daily_reports_tool_lists_reports_newest_first():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"no display: {exc}")
    try:
        from fff.gui import daily_reports_ui

        _report()
        for old in (paths.LOG_DIR / "daily").glob("2*.*"):  # make it yesterday's (a stamp is per second)
            old.rename(old.with_name("20261206_000000" + old.suffix))
        run_daily(RecordingRunner({}, codes=[0, 2]))
        rows = daily_reports_ui._load_all()
        assert len(rows) == 2
        app = daily_reports_ui.DailyReportsApp(root, rows)
        items = app.tree.get_children()
        assert [app.tree.item(i, "values")[1] for i in items] == ["1 stage(s) failed", "2/2 stages OK"]
        ok_row = items[1]
        assert app.tree.item(ok_row, "values")[2:5] == ("3", "0", "2")   # moved+renamed, deleted, errors
        app.tree.selection_set(ok_row)
        app.show_selected()
        assert "Error in tag rule 16: boom" in app.text.get("1.0", "end")
        assert str(app.open_button.cget("state")) == "normal"
    finally:
        root.destroy()
