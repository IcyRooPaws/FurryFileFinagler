"""Auto Handle skips duplicate groups with a file in a protected directory.

Nothing in a protected directory may be moved, so such a group is left in the list for manual
review instead of being half-moved to the duplicates folder.
"""
from unittest import mock

import pytest

import fff  # noqa: F401  (installs the guard)
from fff.common import protected
from fff.gui import duplicate_manager_ui
from fff.gui.duplicate_manager_ui import DuplicateManagerGUI


class _Group:
    def __init__(self, files):
        self.files = files

    def get_priority_sorted_files(self):
        return self.files


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(protected, "_dirs", None)
    safe = tmp_path / "Commissioned Art"
    fav = tmp_path / "Fav"
    dups = tmp_path / "Duplicates"
    for d in (safe, fav, dups):
        d.mkdir()
    protected.set_directories([str(safe)])
    monkeypatch.setattr(duplicate_manager_ui, "messagebox", mock.MagicMock())
    return safe, fav, dups


def _file(path, table="favorites"):
    path.write_bytes(b"same")
    return {"file_path": str(path), "table_name": table}


def _gui(dups, groups):
    gui = object.__new__(DuplicateManagerGUI)
    gui.config = mock.Mock(duplicate_directory=str(dups))
    gui.duplicate_groups = groups
    gui.current_group_index = 0
    gui.log_message = mock.Mock()
    gui.remove_file_from_database = mock.Mock()
    for name in ("root", "status_text", "scan_button", "auto_handle_all_button",
                 "scrollable_frame", "total_duplicates"):
        setattr(gui, name, mock.MagicMock())
    gui.update_navigation_state = mock.Mock()
    gui.display_current_group = mock.Mock()
    return gui


def _handle_by_keeping_first(gui):
    """Stand-in for the merge choice: keep the first file where it is."""
    gui._get_auto_merge_files = lambda group, files: (files[0],) * 4


def test_group_with_a_protected_file_is_skipped_and_nothing_moves(library):
    safe, fav, dups = library
    files = [_file(fav / "a.png"), _file(safe / "a.png", "other_directories")]
    group = _Group(files)
    gui = _gui(dups, [group])
    _handle_by_keeping_first(gui)

    assert gui.auto_handle_current_group(group, files) == "skipped"
    assert (fav / "a.png").exists() and (safe / "a.png").exists()
    assert not any(dups.iterdir())
    assert gui.duplicate_groups == [group]
    duplicate_manager_ui.messagebox.showinfo.assert_called_once()


def test_auto_handle_all_skips_protected_groups_and_handles_the_rest(library):
    safe, fav, dups = library
    protected_group = _Group([_file(fav / "p.png"), _file(safe / "p.png", "other_directories")])
    plain_group = _Group([_file(fav / "x.png"), _file(fav / "x_copy.png")])
    gui = _gui(dups, [protected_group, plain_group])
    _handle_by_keeping_first(gui)
    duplicate_manager_ui.messagebox.askyesno.return_value = True

    gui.auto_handle_all_groups()  # used to loop forever on a group that stayed in the list

    assert gui.duplicate_groups == [protected_group]
    assert (safe / "p.png").exists() and (fav / "p.png").exists()
    assert (fav / "x.png").exists() and not (fav / "x_copy.png").exists()
    assert [p.name for p in dups.iterdir()] == ["x_copy.png"]
    duplicate_manager_ui.messagebox.showinfo.assert_called_once()  # the summary only, no per-group dialog
