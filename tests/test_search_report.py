"""What 'fff fluffle search', 'fff fa sync-external' and 'fff db backup' record for the daily
report (fff.common.run_report). Network and databases are mocked."""
import json
from types import SimpleNamespace

import pytest

from fff.common import backup, run_report
from fff.fluffle import fa_matches, ops, search, sync_external_fa_sources as fa_sync


@pytest.fixture
def report(tmp_path, monkeypatch):
    """Record in-process, as a stage run by 'fff daily' does; returns a reader for the events."""
    run_dir = tmp_path / "run"
    monkeypatch.setenv(run_report.ENV_DIR, str(run_dir))
    monkeypatch.setenv(run_report.ENV_STAGE, "test_stage")
    monkeypatch.setattr(run_report, "_file", None)
    monkeypatch.setattr(run_report, "_disabled", False)

    def read():
        run_report._close()
        return [json.loads(line) for f in sorted(run_dir.glob("*.jsonl"))
                for line in f.read_text("utf-8").splitlines()]

    yield read
    run_report._close()


@pytest.fixture(autouse=True)
def no_operation_db(monkeypatch):
    monkeypatch.setattr(ops, "operation_logger", lambda: None)


def items(events, kind):
    return [{**e["fields"], "step": e["step"]} for e in events if e["type"] == "item" and e["kind"] == kind]


def counts(events):
    out = {}
    for e in events:
        if e["type"] == "count":
            out[(e["step"], e["name"])] = out.get((e["step"], e["name"]), 0) + e["n"]
    return out


def values(events):
    return {(e["step"], e["name"]): e["value"] for e in events if e["type"] == "value"}


# --- fff fluffle search -------------------------------------------------------------------------

class _Connection:
    def close(self):
        pass


def test_search_records_sources_and_misses_per_folder(tmp_path, monkeypatch, report):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    for name in ("a.png", "b.png", "c.png"):
        (inbox / name).write_bytes(b"x")
    config = {
        "database": {},
        "search": {"image_directories": [str(inbox)], "file_extensions": [".png"],
                   "delay_between_searches": 0, "save_json_responses": False,
                   "not_found_directory": str(tmp_path / "not_found")},
        "e621": {}, "furaffinity": {}, "fuzzysearch": {},
    }
    results = {
        "a.png": {"results": [{"match": "exact", "platform": "e621", "id": "123",
                               "url": "https://e621.net/posts/123"}]},
        "b.png": {"results": []},
        "c.png": None,  # the reverse search failed
    }
    processed = []
    monkeypatch.setattr(search, "parse_args", lambda argv=None: SimpleNamespace())
    monkeypatch.setattr(search.fff_config, "load", lambda: {})
    monkeypatch.setattr(search, "load_config", lambda: config)
    monkeypatch.setattr(search.run_folders, "apply", lambda cfg, args, reroute=None: (cfg, []))
    monkeypatch.setattr(search, "init_database", lambda db_config: _Connection())
    monkeypatch.setattr(search, "get_processed_images", lambda connection: set())
    monkeypatch.setattr(search, "get_firefox_cookies", lambda: None)
    monkeypatch.setattr(search, "search_image_fluffle", lambda path, limit: results[path.name])
    monkeypatch.setattr(search, "store_search_results", lambda connection, path, res, *a: (
        True, "123" if path.name == "a.png" else None, None, 1))
    monkeypatch.setattr(search, "process_single_image", lambda path, post_id, cfg, **kw: processed.append(post_id) or True)
    monkeypatch.setattr(search, "cleanup_old_responses", lambda *a, **k: None)

    search.main.__wrapped__([])

    events = report()
    step = f"Search: {inbox}"
    got = counts(events)
    assert got[(step, "Images found")] == 3
    assert got[(step, "Images searched")] == 3
    assert got[(step, "Sources found (e621)")] == 1
    assert got[(step, "No source found")] == 1
    assert got[(step, "Search failed")] == 1
    assert processed == ["123"]
    found = items(events, "Source found")
    assert [(i["file"], i["site"], i["url"], i["step"]) for i in found] == [
        ("a.png", "e621", "https://e621.net/posts/123", step)]
    assert [i["file"] for i in items(events, "No source found")] == ["b.png"]
    assert (tmp_path / "not_found" / "b.png").exists()  # the move itself is recorded automatically
    assert values(events)[("", "Exact matches found")] == 1


def test_fa_match_records_favorite_and_download(tmp_path, monkeypatch, report):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    image = inbox / "1.artist_x.png"
    image.write_bytes(b"x")

    def download(post_data, download_dir, *args):
        target = download_dir / "artist-General-FA-7.png"
        target.write_bytes(b"bigger file")
        return target

    monkeypatch.setattr(fa_matches, "get_fa_post_data", lambda post_id, cookies: {
        "post_id": post_id, "tags": [], "download_url": "u"})
    monkeypatch.setattr(fa_matches, "check_if_fa_favorited", lambda post_id, cookies: False)
    monkeypatch.setattr(fa_matches, "add_to_fa_favorites", lambda post_id, cookies: True)
    monkeypatch.setattr(fa_matches, "download_fa_post", download)
    monkeypatch.setattr(fa_matches.time, "sleep", lambda s: None)

    config = {"search": {"image_directories": [str(inbox)]}}
    with run_report.step(f"Search: {inbox}"):
        assert fa_matches.process_single_fa_image(image, "fa_7", config, download_dir=tmp_path / "dl",
                                                  source_found_dir=tmp_path / "found", cookies=object())

    events = report()
    step = f"Search: {inbox} › Process FurAffinity matches"
    got = counts(events)
    assert got[(step, "Favorited on FurAffinity")] == 1
    assert got[(step, "Downloaded (FurAffinity)")] == 1
    [faved] = items(events, "Favorited on FurAffinity")
    assert faved["url"] == "https://www.furaffinity.net/view/7/"
    [downloaded] = items(events, "Downloaded")
    assert downloaded["site"] == "FurAffinity" and downloaded["saved_as"].endswith("artist-General-FA-7.png")


def test_nothing_is_recorded_outside_fff_daily(tmp_path, monkeypatch):
    monkeypatch.delenv(run_report.ENV_DIR, raising=False)
    search._report_source(tmp_path / "a.png", "e621", "e621_5")
    search._report_no_source(tmp_path / "a.png")
    assert not list(tmp_path.rglob("*.jsonl"))


# --- fff fa sync-external -----------------------------------------------------------------------

def test_fa_sync_records_its_counts_and_statistics(monkeypatch, report):
    monkeypatch.setattr(fa_sync, "load_config", lambda: {"database": {}})
    monkeypatch.setattr(fa_sync.fff_config, "load", lambda: {})
    monkeypatch.setattr(fa_sync.fff_config, "database_names", lambda cfg: {"archive": "archive"})
    monkeypatch.setattr(fa_sync.db, "try_connect_with", lambda *a, **k: _Connection())
    monkeypatch.setattr(fa_sync, "create_table_if_not_exists", lambda conn: True)
    monkeypatch.setattr(fa_sync, "get_external_fa_sources", lambda conn: [
        {"source_link": "https://www.furaffinity.net/view/1/"},
        {"source_link": "https://www.furaffinity.net/view/2/"},
        {"source_link": "https://www.furaffinity.net/view/3/"},
        {"source_link": "https://www.furaffinity.net/full/nope"},
    ])
    monkeypatch.setattr(fa_sync, "get_existing_post_ids", lambda conn: {"1"})
    monkeypatch.setattr(fa_sync, "insert_new_source", lambda conn, link, post_id: True)
    monkeypatch.setattr(fa_sync, "get_firefox_cookies", lambda: object())
    monkeypatch.setattr(fa_sync, "get_unchecked_sources", lambda conn: [
        {"id": 10, "post_id": "2", "source_link": "https://www.furaffinity.net/view/2/"},
        {"id": 11, "post_id": "3", "source_link": "https://www.furaffinity.net/view/3/"},
    ])
    monkeypatch.setattr(fa_sync, "check_if_fa_favorited", lambda post_id, cookies: post_id == "3")
    monkeypatch.setattr(fa_sync, "add_to_fa_favorites", lambda post_id, cookies: True)
    monkeypatch.setattr(fa_sync, "update_source_check_status", lambda *a: True)
    monkeypatch.setattr(fa_sync, "update_check_attempt", lambda *a: True)
    monkeypatch.setattr(fa_sync, "get_statistics", lambda conn: {
        "total": 3, "checked_count": 3, "favorited_count": 3, "unchecked_count": 0, "invalid_links": 0})
    monkeypatch.setattr(fa_sync.time, "sleep", lambda s: None)

    fa_sync.main.__wrapped__()

    events = report()
    got = counts(events)
    collect, favorite = "Collect FA links from e621", "Favorite unchecked sources"
    assert got[(collect, "New sources added")] == 2
    assert got[(collect, "Already tracked")] == 1
    assert got[(collect, "Invalid links")] == 1
    assert got[(favorite, "Unchecked sources found")] == 2
    assert got[(favorite, "Favorited on FurAffinity")] == 1
    assert got[(favorite, "Already favorited")] == 1
    assert [(i["post"], i["url"]) for i in items(events, "Favorited on FurAffinity")] == [
        ("2", "https://www.furaffinity.net/view/2/")]
    stats = values(events)
    assert stats[("", "Total tracked sources")] == 3
    assert stats[("", "Unchecked sources")] == 0


# --- fff db backup ------------------------------------------------------------------------------

class _Cursor:
    def execute(self, *args):
        pass

    def fetchone(self):
        return ("8.0.0",)

    def close(self):
        pass


class _ServerConnection(_Connection):
    def cursor(self):
        return _Cursor()

    def rollback(self):
        pass


def test_backup_records_folder_and_totals(tmp_path, monkeypatch, report):
    def dump(conn, live, prod, renames, path):
        path.write_bytes(b"x" * 10)
        return {"t1": 5, "t2": 7}

    monkeypatch.setattr(backup.fff_config, "load", lambda: {})
    monkeypatch.setattr(backup.fff_config, "environment", lambda cfg: "prod")
    monkeypatch.setattr(backup.fff_config, "database_name", lambda cfg, m: f"{m}_db")
    monkeypatch.setattr(backup.fff_config, "prod_database_name", lambda cfg, m: f"{m}_db")
    monkeypatch.setattr(backup.db, "connect_server", lambda cfg: _ServerConnection())
    monkeypatch.setattr(backup, "_dump_database", dump)

    folder = backup.create(modules=("fluffle", "sorter"), root=tmp_path / "backups", progress=lambda m: None)

    events = report()
    got_values = values(events)
    assert got_values[("", "Backup folder")] == str(folder)
    assert got_values[("", "Tables")] == 4
    assert got_values[("", "Rows")] == 24
    assert got_values[("", "Total size")] == "20 bytes"
    assert got_values[("Back up fluffle", "Database")] == "fluffle_db"
    assert counts(events)[("Back up sorter", "Rows backed up")] == 12


def test_prune_records_each_removed_backup(tmp_path, report):
    for day in range(1, 5):
        folder = tmp_path / f"2026110{day}_000000_prod"
        folder.mkdir()
        (folder / "manifest.json").write_text(json.dumps({"created": "x", "databases": {}}))

    removed = backup.prune(keep=2, root=tmp_path)

    events = report()
    assert len(removed) == 2
    assert counts(events)[("Remove old backups", "Old backups removed")] == 2
    assert [i["backup"] for i in items(events, "Old backup removed")] == [
        "20261101_000000_prod", "20261102_000000_prod"]
    assert values(events)[("Remove old backups", "Backups kept")] == 2
