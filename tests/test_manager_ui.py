import importlib.util

import pytest

from fff.gui.manager_ui import PAGES, TOOLS


def test_manager_pages_and_actions_are_navigable():
    assert len(PAGES) >= 5
    assert len({page.title for page in PAGES}) == len(PAGES)
    for page in PAGES:
        assert page.title and page.detail
        assert page.actions
        for action in page.actions:
            assert action.title and action.detail
            assert action.command and all(isinstance(part, str) and part for part in action.command)


def test_manager_separates_read_only_and_changing_actions():
    actions = {action.title: action for page in PAGES for action in page.actions}

    assert not actions["Check setup"].changes_data
    assert not actions["Preview daily workflow"].changes_data
    assert actions["Run daily workflow"].changes_data


def test_manager_gallery_uses_local_only_url():
    gallery = next(action for page in PAGES for action in page.actions
                   if action.title == "Open archive gallery")
    assert gallery.browser_url == "http://127.0.0.1:5000"


def test_manager_tools_are_unique_and_embeddable():
    assert len({tool.key for tool in TOOLS}) == len(TOOLS)
    assert len({tool.title for tool in TOOLS}) == len(TOOLS)
    for tool in TOOLS:
        assert tool.title and tool.detail and tool.command
        assert importlib.util.find_spec(tool.module) is not None, tool.module


def test_cards_that_open_a_tool_name_a_real_tool():
    tools = {tool.key: tool for tool in TOOLS}
    openers = [action for page in PAGES for action in page.actions if action.tool]
    assert any(action.tool == "daily-reports" for action in PAGES[0].actions)
    for action in openers:
        assert action.tool in tools and action.command == tools[action.tool].command
        assert not action.changes_data


def test_manager_warns_before_tools_that_delete():
    tools = {tool.key: tool for tool in TOOLS}

    assert "Recycle Bin" in tools["blacklist-review"].warning
    assert tools["duplicates"].warning
    assert tools["settings"].warning is None
    assert tools["tag-rules"].warning is None


# --- Tk-backed tests (skipped where no display is available) --------------------------------

@pytest.fixture
def tk_root():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"no display: {exc}")
    root.geometry("300x200")
    yield root
    try:
        root.destroy()
    except tk.TclError:
        pass


def test_tool_host_accepts_root_window_calls(tk_root):
    from fff.gui.host import ToolHost

    titles, closes = [], []
    host = ToolHost(tk_root, on_title=titles.append)
    host.title("Tag Sort Configuration")
    host.geometry("1280x740")
    host.minsize(820, 480)
    host.configure(bg="#FFFFFF")
    host.protocol("WM_DELETE_WINDOW", lambda: closes.append(True))

    assert titles == ["Tag Sort Configuration"]
    assert host.title() == "Tag Sort Configuration"
    assert host.request_close() is False  # the handler chose not to destroy
    assert closes == [True]


def test_tool_host_quit_closes_only_the_tool(tk_root):
    from fff.gui.host import ToolHost

    host = ToolHost(tk_root)
    host.quit()

    assert not host.winfo_exists()
    assert tk_root.winfo_exists()


def test_tool_host_shortcuts_only_reach_the_visible_tool(tk_root):
    from fff.gui.host import ToolHost, _KeyRouter

    hits = []
    visible, hidden = ToolHost(tk_root), ToolHost(tk_root)
    visible.bind("<Control-s>", lambda e: hits.append("visible"))
    hidden.bind("<Control-s>", lambda e: hits.append("hidden"))
    visible.pack(fill="both", expand=True)
    tk_root.update()

    _KeyRouter.of(visible).dispatch("<Control-s>", None)
    assert hits == ["visible"]

    visible.destroy()
    hidden.pack(fill="both", expand=True)
    tk_root.update()
    _KeyRouter.of(hidden).dispatch("<Control-s>", None)
    assert hits == ["visible", "hidden"]


def test_manager_navigates_every_page_and_tool_without_opening_tools(tk_root):
    from fff.gui.manager_ui import ManagerApp

    app = ManagerApp(tk_root)
    for index, page in enumerate(PAGES):
        app.show(("page", index))
        assert app.title_label.cget("text") == page.title
    for tool in TOOLS:
        app.show(("tool", tool.key))
        assert app.title_label.cget("text") == tool.title
    assert app.tool_hosts == {}
    assert str(app.stop_web_button.cget("state")) == "disabled"


# --- commands that used to ask in a console ---------------------------------------------------

def _all_actions():
    return [action for page in PAGES for action in page.actions]


def _manager_command_lines():
    """Every command line the Manager can start: one per form option (with every folder and
    tick box filled in), else the plain command."""
    for action in _all_actions():
        if action.form is None:
            yield action.title, list(action.command)
            continue
        extras = [part for field in action.form.folders for part in (field.flag, "D:/Example")]
        for check in action.form.checks:
            yield f"{action.title}: {check.off}", list(action.command) + extras + [check.off]
        for option in action.form.options or (None,):
            args = [] if option is None else list(option.args) + (["5"] if option.number is not None else [])
            label = action.title if option is None else f"{action.title}: {option.label}"
            yield label, list(action.command) + args + extras + [c.on for c in action.form.checks]


@pytest.mark.parametrize("title,argv", list(_manager_command_lines()), ids=lambda v: v if isinstance(v, str) else "")
def test_every_manager_command_line_is_accepted(title, argv, monkeypatch, capsys):
    """The options a Form adds are real options of that command (checked by parsing them with --help)."""
    from fff.cli.app import main
    from fff.common import config as fff_config

    def missing(*a, **k):
        raise fff_config.ConfigError("config.yaml not found")

    monkeypatch.setattr(fff_config, "load", missing)
    try:
        code = main(argv + ["--help"])
    except SystemExit as exc:
        code = exc.code
    assert code == 0, (title, capsys.readouterr())


def test_no_manager_action_needs_a_console():
    """Commands known to prompt are only run with a Form (or the flag that skips the prompt)."""
    actions = {action.command[:3]: action for action in _all_actions()}
    for prompting in (("e621", "files", "unfavorited"), ("e621", "report", "takedowns"),
                      ("fa", "rename-authors")):
        assert actions[prompting].form is not None, prompting
    copy = next(a for a in _all_actions() if a.command[:2] == ("db", "copy-data"))
    assert "--yes" in copy.command
    deleting = [o for o in actions[("e621", "files", "unfavorited")].form.options if "delete" in o.args[1]]
    assert deleting and all("--yes" in o.args and o.changes_data for o in deleting)


def test_form_args_builds_options_and_validates(tmp_path):
    from fff.gui.manager_ui import FolderField, Form, Option, form_args

    form = Form("Show:", (Option("Stats", ("--stats",)),
                          Option("One", ("--takedown",), number="Takedown ID"),
                          Option("Rename", ("--yes",), changes_data=True)),
                folders=(FolderField("--directory", "Folder"),))
    assert form_args(form, 0) == (("--stats",), False, ["Stats"])
    assert form_args(form, 1, " 42 ")[:2] == (("--takedown", "42"), False)
    assert form_args(form, 2, folders={"--directory": str(tmp_path)}) == (
        ("--yes", "--directory", str(tmp_path)), True, ["Rename", f"Folder: {tmp_path}"])
    for bad in ("", "abc", "0", "-3"):
        with pytest.raises(ValueError):
            form_args(form, 1, bad)
    with pytest.raises(ValueError):
        form_args(form, 0, folders={"--directory": str(tmp_path / "missing")})


def test_form_args_passes_only_what_changed(tmp_path):
    from fff.gui.manager_ui import Check, FolderField, Form, form_args

    form = Form(folders=(FolderField("--folder", "Search", required=True),
                         FolderField("--not-found", "No source", must_exist=False)),
                checks=(Check("Subfolders", "--recursive", "--no-recursive"),))
    current = {"--not-found": "D:/No Source", "--recursive": True}
    source = str(tmp_path)

    with pytest.raises(ValueError, match="choose a folder"):
        form_args(form, current=current)
    # an untouched value (even written with the other slash) is left to config
    args, changes, _ = form_args(form, folders={"--folder": source, "--not-found": "D:\\No Source"},
                                 checks={"--recursive": True}, current=current)
    assert args == ("--folder", source) and changes is None
    # a new destination may not exist yet, but must be a full path
    args, _, summary = form_args(form, folders={"--folder": source, "--not-found": "E:/New/Place"},
                                 checks={"--recursive": False}, current=current)
    assert args == ("--folder", source, "--not-found", "E:/New/Place", "--no-recursive")
    assert summary == [f"Search: {source}", "No source: E:/New/Place", "Subfolders: no"]
    with pytest.raises(ValueError, match="full path"):
        form_args(form, folders={"--folder": source, "--not-found": "relative/dir"}, current=current)


def test_form_dialog_returns_the_chosen_options(tk_root):
    from fff.gui.manager_ui import FormDialog

    takedowns = next(a for a in _all_actions() if a.command == ("e621", "report", "takedowns"))
    dialog = FormDialog(tk_root, takedowns, wait=False)
    dialog.choice.set(2)  # one takedown
    dialog._sync_numbers()
    dialog.numbers[2][0].set("nope")
    dialog.submit()
    assert dialog.result is None and dialog.error.cget("text")
    dialog.numbers[2][0].set("123")
    dialog.submit()
    assert dialog.result == (("--takedown", "123"), False, ["One takedown and the posts it affects"])

    cancelled = FormDialog(tk_root, takedowns, wait=False)
    cancelled.cancel()
    assert cancelled.result is None


class _NoConsole:
    def isatty(self):
        return False


@pytest.mark.parametrize("module", ["fff.archive.scripts.database.view_takedown_details",
                                    "fff.archive.scripts.file_management.manage_unfavorited_posts"])
def test_menu_scripts_refuse_to_wait_without_a_console(module, monkeypatch, capsys):
    import importlib
    import sys

    monkeypatch.setattr(sys, "stdin", _NoConsole())
    script = importlib.import_module(module)
    monkeypatch.setattr(script, "load_config", lambda: pytest.fail("must stop before loading config"))
    assert script.main([]) == 2
    assert "no console" in capsys.readouterr().out


def test_fa_rename_without_a_console_only_previews(monkeypatch, capsys):
    import sys

    from fff.fluffle import rename_fa_authors as renamer

    runs = []
    monkeypatch.setattr(sys, "stdin", _NoConsole())
    monkeypatch.setattr(renamer, "process_files", lambda files, mappings, dry_run: runs.append(dry_run))
    renamer.run_renames(["a-FA-b.png"], [("1", "a")], renamer.parse_args([]))
    assert runs == [True]
    assert "--yes" in capsys.readouterr().out

    runs.clear()
    renamer.run_renames(["a-FA-b.png"], [("1", "a")], renamer.parse_args(["--yes"]))
    assert runs == [False]
    assert renamer.choose_directory("D:/configured", renamer.parse_args([])) == "D:/configured"
    assert renamer.choose_directory("D:/configured", renamer.parse_args(["--directory", "E:/x"])) == "E:/x"


def test_null_device_is_not_a_console():
    """The Manager gives commands NUL as stdin; on Windows NUL claims isatty(), but nobody can answer."""
    import io
    import os

    from fff.common.console import is_interactive

    with open(os.devnull) as null:
        assert not is_interactive(null)
    assert not is_interactive(io.StringIO(""))


def test_search_one_folder_dialog_starts_from_the_current_folders(tk_root, tmp_path, monkeypatch):
    from fff.gui import manager_ui

    current = {d.flag: f"D:/Configured/{d.dest}" for d in manager_ui.run_folders.DESTINATIONS}
    current.update({"--recursive": True, "--reprocess": False})
    monkeypatch.setattr(manager_ui, "_source_search_current", lambda: current)
    action = next(a for a in _all_actions() if a.title == "Search one folder")

    dialog = manager_ui.FormDialog(tk_root, action, wait=False)
    assert dialog.folders["--not-found"].get() == "D:/Configured/not_found"
    assert dialog.checks["--recursive"].get() is True
    dialog.submit()
    assert dialog.result is None and "choose a folder" in dialog.error.cget("text")

    dialog.folders["--folder"].set(str(tmp_path))
    dialog.folders["--not-found"].set("E:/Elsewhere")
    dialog.submit()
    args, changes, summary = dialog.result
    assert args == ("--folder", str(tmp_path), "--not-found", "E:/Elsewhere")
    assert changes is None  # the action's own changes_data applies
    assert "No source found: E:/Elsewhere" in summary


# --- fluffle search: one-run folders ---------------------------------------------------------

def _search_args(*argv):
    from fff.fluffle import search

    return search.parse_args(list(argv))


def _fluffle_config():
    return {"search": {"image_directories": ["D:/Inbox"], "recursive_search": True,
                       "not_found_directory": "D:/No Source"},
            "e621": {"download_directory": "D:/Sort", "blacklisted_directory": "D:/Black"},
            "furaffinity": {"download_directory": "D:/Sort"}}


def test_search_without_options_uses_config_unchanged():
    from fff.fluffle import run_folders

    config = _fluffle_config()
    run, changes = run_folders.apply(config, _search_args())
    assert run == config and changes == []


def test_search_options_override_one_run_only(tmp_path):
    from fff.fluffle import run_folders

    config = _fluffle_config()
    run, changes = run_folders.apply(config, _search_args(
        "--folder", str(tmp_path), "--no-recursive", "--reprocess",
        "--not-found", "E:/Nope", "--blacklisted", "E:/Black", "--fa-downloads", "E:/FA"))
    assert run["search"]["image_directories"] == [str(tmp_path)]
    assert run["search"]["recursive_search"] is False and run["search"]["allow_reprocessing"] is True
    assert run["search"]["not_found_directory"] == "E:/Nope"
    assert run["e621"]["blacklisted_directory"] == run["furaffinity"]["blacklisted_directory"] == "E:/Black"
    assert run["furaffinity"]["download_directory"] == "E:/FA"
    assert run["e621"]["download_directory"] == "D:/Sort"
    assert config == _fluffle_config()  # the loaded config itself is untouched
    assert len(changes) == 6


def test_search_options_are_checked(tmp_path):
    from fff.fluffle import run_folders

    with pytest.raises(ValueError, match="not a folder"):
        run_folders.apply(_fluffle_config(), _search_args("--folder", str(tmp_path / "missing")))
    with pytest.raises(ValueError, match="full path"):
        run_folders.apply(_fluffle_config(), _search_args("--not-found", "relative"))
    with pytest.raises(ValueError, match="being searched"):
        run_folders.apply(_fluffle_config(), _search_args("--folder", str(tmp_path), "--not-found", str(tmp_path)))


def test_search_options_follow_the_test_environment():
    from fff.fluffle import run_folders

    run, changes = run_folders.apply(_fluffle_config(), _search_args("--not-found", "E:/Nope"),
                                     reroute=lambda path: "T:/test/" + path[0])
    assert run["search"]["not_found_directory"] == "T:/test/E"
    assert "T:/test/E" in changes[0]


def test_current_values_show_what_a_run_would_use():
    from fff.fluffle import run_folders

    values = run_folders.current_values(_fluffle_config())
    assert values["--not-found"] == "D:/No Source"
    assert values["--blacklisted"] == "D:/Black"
    assert values["--fa-originals"] == ""
    assert values["--recursive"] is True and values["--reprocess"] is False


def test_excluded_folder_names_only_count_below_the_searched_folder(tmp_path):
    from fff.fluffle.search import get_image_files

    inbox = tmp_path / "Sort Me" / "inbox"
    (inbox / "cache").mkdir(parents=True)
    (inbox / "a.png").write_bytes(b"x")
    (inbox / "cache" / "b.png").write_bytes(b"x")
    found = get_image_files(str(inbox), [".png"], recursive=True, exclude_dirs=["Sort Me", "cache"],
                            ignore_filename_filter=True)
    assert [f.name for f in found] == ["a.png"]
