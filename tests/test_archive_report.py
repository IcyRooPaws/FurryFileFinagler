"""What 'fff e621 sync' and 'fff e621 ai process' record for the daily report (fff.common.run_report)."""
import json

import pytest

from fff.archive import ai_processing, download
from fff.common import run_report


@pytest.fixture
def report(tmp_path, monkeypatch):
    """Record in-process, as a stage run by 'fff daily' does; returns a reader for the events."""
    run_dir = tmp_path / "run"
    monkeypatch.setenv(run_report.ENV_DIR, str(run_dir))
    monkeypatch.setenv(run_report.ENV_STAGE, "e621_sync")
    monkeypatch.setattr(run_report, "_file", None)
    monkeypatch.setattr(run_report, "_disabled", False)

    def read():
        run_report._close()
        return [json.loads(line) for f in sorted(run_dir.glob("*.jsonl"))
                for line in f.read_text("utf-8").splitlines()]

    yield read
    run_report._close()


def items(events, kind):
    return [e for e in events if e["type"] == "item" and e["kind"] == kind]


def counts(events):
    out = {}
    for e in events:
        if e["type"] == "count":
            out[(e["step"], e["name"])] = out.get((e["step"], e["name"]), 0) + e["n"]
    return out


# --- missing-file downloads -----------------------------------------------------------------------

class FakeCursor:
    def __init__(self, conn):
        self.conn, self.rows = conn, []

    def execute(self, sql, params=()):
        self.conn.executed.append((" ".join(sql.split()), params))
        self.rows = self.conn.missing if "FROM posts" in sql and "file_path IS NULL" in sql else []

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def close(self):
        pass


class FakeConn:
    def __init__(self, missing):
        self.missing, self.executed = missing, []

    def cursor(self, *args, **kwargs):
        return FakeCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass


class FakeResponse:
    def __init__(self, status_code, body=b""):
        self.status_code, self.body = status_code, body

    def iter_content(self, chunk_size=8192):
        yield self.body


@pytest.fixture
def no_network(monkeypatch):
    monkeypatch.setattr(download.time, "sleep", lambda *_: None)
    monkeypatch.setattr(download, "generate_media_hash", lambda *a, **k: None)


def run_download(tmp_path, monkeypatch, response):
    monkeypatch.setattr(download, "api_get", lambda url, **kw: response)
    conn = FakeConn([(123, "https://static1.e621.net/data/aa/bb/abc.png", "artist-safe-123.png", "safe")])
    missing_dir = tmp_path / "missing"
    with run_report.step("Download missing files"):
        download.download_missing_files(conn, {"missing_files_directory": str(missing_dir)}, {})
    return conn, missing_dir


def test_a_downloaded_file_is_recorded(tmp_path, monkeypatch, report, no_network):
    conn, missing_dir = run_download(tmp_path, monkeypatch, FakeResponse(200, b"image bytes"))

    target = missing_dir / "artist-safe-123.png"
    assert target.read_bytes() == b"image bytes"
    events = report()
    [downloaded] = items(events, "Downloaded")
    assert downloaded["step"] == "Download missing files"
    assert downloaded["fields"] == {"post_id": 123, "path": str(target), "size": len(b"image bytes")}
    assert counts(events)[("Download missing files", "Files downloaded")] == 1
    assert not items(events, "Download failed")
    assert [(e["name"], e["value"]) for e in events if e["type"] == "value"] == [("Posts with missing files", 1)]


def test_a_failed_download_is_recorded_with_its_reason(tmp_path, monkeypatch, report, no_network):
    run_download(tmp_path, monkeypatch, FakeResponse(404))

    events = report()
    [failed] = items(events, "Download failed")
    assert failed["fields"] == {"post_id": 123, "url": "https://static1.e621.net/data/aa/bb/abc.png",
                                "reason": "HTTP 404"}
    assert counts(events)[("Download missing files", "Downloads failed")] == 1
    assert not items(events, "Downloaded")


def test_downloads_record_nothing_outside_fff_daily(tmp_path, monkeypatch, no_network):
    monkeypatch.delenv(run_report.ENV_DIR, raising=False)
    run_download(tmp_path, monkeypatch, FakeResponse(200, b"x"))
    assert (tmp_path / "missing" / "artist-safe-123.png").exists()
    assert not list(tmp_path.glob("**/*.jsonl"))


# --- AI post processing ---------------------------------------------------------------------------

def test_ai_processing_reports_each_category_under_its_own_step(monkeypatch, report):
    monkeypatch.setattr(ai_processing, "cleanup_ai_generated_posts", lambda *a, **k: {
        "total_found": 2, "files_exist": 2, "unfavorited": 2, "unfavorite_failed": 0,
        "files_deleted": 2, "files_failed": 0, "posts_deleted": 2, "dry_run": False})
    monkeypatch.setattr(ai_processing, "load_ai_tags", lambda path: ["ai_generated"])
    monkeypatch.setattr(ai_processing, "fetch_ai_tagged_posts", lambda conn, tags: [{"id": 1}, {"id": 2}, {"id": 3}])
    monkeypatch.setattr(ai_processing, "log_ai_artists", lambda conn, posts: None)
    monkeypatch.setattr(ai_processing, "process_ai_tagged_posts", lambda conn, cfg, posts: (2, 1))
    monkeypatch.setattr(ai_processing, "load_ai_flagged_artists", lambda conn: [])

    assert ai_processing.run_ai_processing(object(), {}) is True

    found = counts(report())
    assert found[("AI post processing › Deleted as AI", "Posts removed")] == 2
    assert found[("AI post processing › Deleted as AI", "Files trashed")] == 2
    assert found[("AI post processing › AI tags", "Posts removed")] == 2
    assert found[("AI post processing › AI tags", "Removals failed")] == 1
    assert not any(step.endswith("AI artists") for step, _ in found)


# --- unfavorited posts ----------------------------------------------------------------------------

def test_unfavorited_posts_are_listed_by_id(monkeypatch, report):
    from fff.archive import sync

    posts = [{"id": 5, "file_name": "a-safe-5.png", "rating": "safe"},
             {"id": 6, "file_name": "b-explicit-6.png", "rating": "explicit"}]
    monkeypatch.setattr(sync, "get_unfavorited_posts", lambda conn, ids: posts)
    monkeypatch.setattr(sync, "unfavorite_limit", lambda conn, cfg: 100)
    monkeypatch.setattr(sync, "archive_unfavorited_posts", lambda conn, p: True)
    monkeypatch.setattr(sync, "unfavorite_fa_sources", lambda conn, ids, cfg: 1)
    monkeypatch.setattr(sync, "delete_posts_from_db", lambda conn, ids: None)

    with run_report.step("Unfavorited posts"):
        sync.handle_unfavorited_posts(object(), {1, 2}, {"delete_unfavorited_files": False})

    events = report()
    assert [i["fields"]["post_id"] for i in items(events, "Unfavorited")] == [5, 6]
    assert counts(events)[("Unfavorited posts", "Unfavorited posts removed")] == 2
    assert counts(events)[("Unfavorited posts", "FA submissions unfavorited")] == 1
