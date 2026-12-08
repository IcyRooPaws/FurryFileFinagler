"""`fff sort workflow` tells the daily report (fff.common.run_report) what each step did."""
import json
import logging
from types import SimpleNamespace

import pytest

import fff.sorter.features.tag_sorter as tag_sorter_module
import fff.sorter.handlers as handlers
from fff.common import run_report
from fff.sorter import workflow


@pytest.fixture
def report_dir(tmp_path, monkeypatch):
    """Record as a ``fff daily`` stage would, into a tmp folder; returns a reader of its events."""
    run_dir = tmp_path / "run"
    monkeypatch.setenv(run_report.ENV_DIR, str(run_dir))
    monkeypatch.setenv(run_report.ENV_STAGE, "02")
    monkeypatch.setattr(run_report, "_file", None)
    monkeypatch.setattr(run_report, "_disabled", False)

    def events():
        run_report._close()  # flushes and releases the file so it can be read (and deleted on Windows)
        return [json.loads(line) for f in sorted(run_dir.glob("*.jsonl"))
                for line in f.read_text("utf-8").splitlines()]

    yield events
    run_report._close()


class _FakeDatabaseManager:
    def __init__(self, config):
        pass

    def clear_table(self, name):
        pass


class _FakeTagSorter:
    calls = []

    def __init__(self, config, e621_config, db_manager=None):
        pass

    def sort_by_tags(self, **kwargs):
        _FakeTagSorter.calls.append(kwargs)
        return {'db_matches': 5, 'files_found': 4, 'moved': 3, 'dates_set': 0, 'missing': 1}


def _config(rules, base_dirs=None):
    return SimpleNamespace(
        is_tag_sorting_enabled=lambda: True,
        get_tag_sorting_rules=lambda: rules,
        get_e621_database_config=lambda: {'database': 'e621'},
        get_tag_sorting_base_dirs=lambda: base_dirs or {},
    )


def _counts(events):
    return {(e["step"], e["name"]): e["n"] for e in events if e["type"] == "count"}


def test_each_tag_rule_is_a_step_with_its_numbers(report_dir, monkeypatch, tmp_path):
    monkeypatch.setattr(tag_sorter_module, "TagSorter", _FakeTagSorter)
    monkeypatch.setattr(handlers, "DatabaseManager", _FakeDatabaseManager)
    _FakeTagSorter.calls = []
    rules = [
        {'tags': ['wolf', 'fox'], 'target_directory': str(tmp_path / 'Canines')},
        {'needed_tags': ['dragon'], 'folder_name': 'Dragons'},       # split mode via the global base dirs
        {'folder_name': 'Nothing'},                                  # no tags: skipped
        {'tags': ['cat'], 'enabled': False},                         # disabled: silently skipped
        {'pool_ids': [123], 'base_directories': {}},                 # no destination: skipped
    ]
    config = _config(rules, base_dirs={'pictures': str(tmp_path / 'Tag Sorted')})

    with run_report.step("Tag sorting"):
        total = workflow.step_tag_sort(config, logging.getLogger("test"), dry_run=False)

    assert total == 6
    assert len(_FakeTagSorter.calls) == 2
    events = report_dir()
    counts = _counts(events)
    rule1 = "Tag sorting › Rule 1: wolf, fox → Canines"
    rule2 = "Tag sorting › Rule 2: dragon → Dragons"
    for rule in (rule1, rule2):
        assert counts[(rule, "Files moved")] == 3
        assert counts[(rule, "Posts matched in e621 database")] == 5
        assert counts[(rule, "Files found on disk")] == 4
        assert counts[(rule, "Missing files (in database, not on disk)")] == 1
        assert (rule, "Post dates set") not in counts   # zero counts are not written
    assert counts[("Tag sorting", "Files moved (all rules)")] == 6

    skipped = [e["fields"] for e in events if e["type"] == "item" and e["kind"] == "Skipped tag rules"]
    assert skipped == [
        {'rule': "Rule 3: (no tags) → Nothing", 'reason': "no tags or pool IDs"},
        {'rule': "Rule 5: pool 123", 'reason': "no destination configured"},
    ]


def test_rule_labels_stay_short_and_never_fail():
    many = {'can_have_tags': [f"t{i}" for i in range(8)], 'target_directory': 'D:/Media/Tag Sorted/Misc/'}
    assert workflow._tag_rule_label(4, many) == "Rule 4: t0, t1, t2, t3, t4 +3 more → Misc"
    assert workflow._tag_rule_label(2, {'tags': 'solo', 'pool_ids': 7}) == "Rule 2: solo, pool 7"
    assert workflow._tag_rule_label(9, None) == "Rule 9"


def test_workflow_steps_are_named_in_the_report(report_dir, monkeypatch, tmp_path):
    monkeypatch.setattr(handlers, "DatabaseManager", _FakeDatabaseManager)
    monkeypatch.setattr(workflow, "_install_signal_handlers", lambda: None)
    monkeypatch.setattr(workflow, "Config", lambda path: SimpleNamespace(log_directory=str(tmp_path)))
    monkeypatch.setattr(workflow, "setup_logging", lambda *a, **k: (logging.getLogger("test"), "log"))

    def fake(name):
        def step(*args, **kwargs):
            run_report.count(f"{name} ran")
            return 0
        return step

    for name in ("step_deleted_posts", "step_tag_sort", "step_sort", "step_artist_sort",
                 "step_archive", "step_maintenance", "step_tag_sorted_cleanup"):
        monkeypatch.setattr(workflow, name, fake(name))

    assert workflow.main(["--config", str(tmp_path / "config.yaml")]) == 0

    assert set(_counts(report_dir())) == {
        ("Deleted posts", "step_deleted_posts ran"),
        ("Tag sorting", "step_tag_sort ran"),
        ("Main sort", "step_sort ran"),
        ("Artist sorting", "step_artist_sort ran"),
        ("Archive", "step_archive ran"),
        ("Database maintenance", "step_maintenance ran"),
        ("Empty Tag Sorted folders", "step_tag_sorted_cleanup ran"),
    }


def test_files_left_to_the_artist_scan_are_counted(report_dir):
    sorter = object.__new__(tag_sorter_module.TagSorter)
    sorter.favorite_artist_aliases = ['orf']
    found = {'orf-explicit-1.jpg': 'P:/a/orf-explicit-1.jpg', 'other-safe-2.jpg': 'P:/a/other-safe-2.jpg'}

    with run_report.step("Tag sorting"), run_report.step("Rule 1: wolf → Canines"):
        assert sorter._drop_files_named_after_favorite_artists(found) == 1

    assert _counts(report_dir()) == {
        ("Tag sorting › Rule 1: wolf → Canines",
         "Files left to the artist scan (named after a favorite artist)"): 1,
    }


def test_reporting_is_a_no_op_outside_fff_daily(monkeypatch, tmp_path):
    monkeypatch.delenv(run_report.ENV_DIR, raising=False)
    monkeypatch.setattr(tag_sorter_module, "TagSorter", _FakeTagSorter)
    monkeypatch.setattr(handlers, "DatabaseManager", _FakeDatabaseManager)
    config = _config([{'tags': ['wolf'], 'target_directory': str(tmp_path / 'Canines')}])

    assert workflow.step_tag_sort(config, logging.getLogger("test"), dry_run=True) == 3
    assert not list(tmp_path.glob("**/*.jsonl"))
