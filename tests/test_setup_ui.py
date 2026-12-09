from pathlib import Path

import yaml

from fff.gui import setup_ui


def test_load_documents_uses_examples_without_overwriting_them(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.example.yaml").write_text("database:\n  host: localhost\n", encoding="utf-8")
    (config_dir / "secrets.example.yaml").write_text("database:\n  password: CHANGE_ME\n", encoding="utf-8")
    monkeypatch.setattr(setup_ui.paths, "CONFIG_DIR", config_dir)

    config_path, secrets_path, config, secrets = setup_ui.load_documents()

    assert config == {"database": {"host": "localhost"}}
    assert secrets == {"database": {"password": "CHANGE_ME"}}
    assert config_path == config_dir / "config.yaml"
    assert secrets_path == config_dir / "secrets.yaml"
    assert not config_path.exists()
    assert not secrets_path.exists()


def test_load_documents_adds_missing_defaults_and_keeps_user_values(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.example.yaml").write_text(
        "database:\n  host: localhost\n  port: 3306\nfluffle:\n  enabled: true\n", encoding="utf-8")
    (config_dir / "secrets.example.yaml").write_text("database:\n  password: CHANGE_ME\n", encoding="utf-8")
    (config_dir / "config.yaml").write_text("database:\n  host: db.internal\ncustom: value\n", encoding="utf-8")
    monkeypatch.setattr(setup_ui.paths, "CONFIG_DIR", config_dir)

    _, _, config, secrets = setup_ui.load_documents()

    assert config == {"database": {"host": "db.internal", "port": 3306},
                      "fluffle": {"enabled": True}, "custom": "value"}
    assert secrets == {"database": {"password": "CHANGE_ME"}}


def test_collect_documents_preserves_types_and_same_named_secret_sections():
    class Input:
        def __init__(self, value):
            self.value = value

        def get(self, *args):
            return self.value

    defaults = {"database": {"host": "localhost", "port": 3306, "enabled": True}}
    config_editors = {
        ("database", "host"): ("entry", Input("db.example"), "localhost"),
        ("database", "port"): ("entry", Input("3307"), 3306),
        ("database", "enabled"): ("bool", Input(False), True),
    }
    secrets_editors = {
        ("database", "password"): ("entry", Input("secret"), "CHANGE_ME"),
    }

    config = setup_ui._collect_documents(defaults, config_editors)
    secrets = setup_ui._collect_documents({"database": {"password": "CHANGE_ME"}}, secrets_editors)

    assert config == {"database": {"host": "db.example", "port": 3307, "enabled": False}}
    assert secrets == {"database": {"password": "secret"}}


def test_save_documents_writes_independent_yaml_files(tmp_path: Path):
    config_path = tmp_path / "config" / "config.yaml"
    secrets_path = config_path.with_name("secrets.yaml")

    setup_ui.save_documents(config_path, secrets_path,
                            {"database": {"host": "db"}},
                            {"database": {"password": "secret"}})

    assert yaml.safe_load(config_path.read_text(encoding="utf-8")) == {"database": {"host": "db"}}
    assert yaml.safe_load(secrets_path.read_text(encoding="utf-8")) == {
        "database": {"password": "secret"}}

# --- the Email tab --------------------------------------------------------------------------

import pytest  # noqa: E402

from fff.cli import daily_report  # noqa: E402


def _form(**changes):
    form = setup_ui.email_form({}, {})
    form.update(enabled=True, to="me@example.com; you@example.com", smtp_host=" smtp.example.com ",
                smtp_port="465", security="ssl", username="me@example.com", password="app-pw")
    form.update(changes)
    return form


def test_email_form_starts_from_the_defaults_and_hides_the_placeholder_password():
    form = setup_ui.email_form({"daily_report": {"email": {"to": ["a@example.com", "b@example.com"]}}},
                               {"daily_report": {"email": {"password": "CHANGE_ME"}}})
    assert form["to"] == "a@example.com, b@example.com"
    assert form["password"] == "" and form["enabled"] is False
    assert form["smtp_port"] == "587" and form["security"] == "starttls"
    assert all(form["sections"].values()) and set(form["sections"]) == set(daily_report.SECTIONS)


def test_apply_email_writes_settings_to_config_and_password_to_secrets():
    config = {"daily_report": {"keep_days": 30, "email": {"password": "should not stay here"}}}
    secrets = {"daily_report": {"email": {"password": "CHANGE_ME"}}}
    form = _form(sections={**{k: True for k in daily_report.SECTIONS}, "moves": False}, subject=" ")

    setup_ui.apply_email(config, secrets, form)

    email = config["daily_report"]["email"]
    assert config["daily_report"]["keep_days"] == 30
    assert email["to"] == ["me@example.com", "you@example.com"]
    assert email["smtp_host"] == "smtp.example.com" and email["smtp_port"] == 465 and email["security"] == "ssl"
    assert email["subject"] == daily_report.DEFAULTS["email"]["subject"]
    assert email["sections"]["moves"] is False and "password" not in email
    assert secrets["daily_report"]["email"]["password"] == "app-pw"
    assert setup_ui.email_form(config, secrets)["to"] == "me@example.com, you@example.com"


def test_apply_email_leaves_the_placeholder_alone_when_no_password_is_entered():
    secrets = {"daily_report": {"email": {"password": "CHANGE_ME"}}}
    setup_ui.apply_email({}, secrets, _form(password=""))
    assert secrets["daily_report"]["email"]["password"] == "CHANGE_ME"
    secrets = {}
    setup_ui.apply_email({}, secrets, _form(password="", enabled=False))
    assert secrets == {}


@pytest.mark.parametrize("changes, message", [
    ({"to": ""}, "enter an address in To"),
    ({"smtp_host": ""}, "SMTP server"),
    ({"to": "not-an-address"}, "not an email address"),
    ({"smtp_port": "abc"}, "must be a number"),
    ({"smtp_port": "70000"}, "between 1 and 65535"),
])
def test_apply_email_rejects_incomplete_settings(changes, message):
    with pytest.raises(ValueError, match=message):
        setup_ui.apply_email({}, {}, _form(**changes))


def test_apply_email_allows_blank_server_settings_while_switched_off():
    config = {}
    setup_ui.apply_email(config, {}, _form(enabled=False, to="", smtp_host="", smtp_port=""))
    assert config["daily_report"]["email"]["enabled"] is False
    assert config["daily_report"]["email"]["smtp_port"] == 465  # the usual port for the security picked


def test_settings_tool_has_an_email_tab_and_leaves_email_out_of_the_other_tabs(tmp_path):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    try:
        root.withdraw()
        setup_ui.build(root, tmp_path / "config.yaml")
        notebook = next(w for w in root.winfo_children() if w.winfo_class() == "TNotebook")
        tabs = [notebook.tab(t, "text") for t in notebook.tabs()]
        assert "Email" in tabs and tabs.index("Email") < tabs.index("Credentials")

        def labels(widget):
            for child in widget.winfo_children():
                if child.winfo_class() == "TLabel":
                    yield str(child.cget("text"))
                yield from labels(child)
        texts = list(labels(root))
        assert not any(t.startswith("daily_report.email.") for t in texts)
        assert "daily_report.keep_days" in texts  # the rest of daily_report stays in More Settings
    finally:
        root.destroy()
