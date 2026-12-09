"""Guided first-run configuration and environment checks."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from fff.common import paths
from fff.common.fileops import restrict_to_owner


def _read_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Expected a YAML mapping in {path}")
    return data


def _merge_defaults(defaults: dict, current: dict) -> dict:
    merged = dict(defaults)
    for key, value in current.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_defaults(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_documents(config_path: str | Path | None = None) -> tuple[Path, Path, dict, dict]:
    """Load existing files, falling back to the committed examples on first run."""
    config_path = Path(config_path) if config_path else paths.CONFIG_DIR / "config.yaml"
    secrets_path = config_path.with_name("secrets.yaml")
    config_example = paths.CONFIG_DIR / "config.example.yaml"
    secrets_example = paths.CONFIG_DIR / "secrets.example.yaml"
    config = _merge_defaults(_read_yaml(config_example), _read_yaml(config_path)) if config_path.exists() \
        else _read_yaml(config_example)
    secrets = _merge_defaults(_read_yaml(secrets_example), _read_yaml(secrets_path)) if secrets_path.exists() \
        else _read_yaml(secrets_example)
    return config_path, secrets_path, config, secrets


def _flatten(data: dict, prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Any]]:
    fields = []
    for key, value in data.items():
        path = prefix + (str(key),)
        if isinstance(value, dict) and value:
            fields.extend(_flatten(value, path))
        else:
            fields.append((path, value))
    return fields


def _set_path(data: dict, path: tuple[str, ...], value: Any) -> None:
    section = data
    for key in path[:-1]:
        section = section.setdefault(key, {})
    section[path[-1]] = value


def _display_value(value: Any) -> str:
    if isinstance(value, (list, dict)):
        return yaml.safe_dump(value, sort_keys=False, allow_unicode=True).rstrip()
    return "" if value is None else str(value)


def _parse_value(raw: str, original: Any) -> Any:
    if original is None:
        return raw if raw else None
    if isinstance(original, bool):
        value = raw if isinstance(raw, bool) else yaml.safe_load(raw)
        if not isinstance(value, bool):
            raise ValueError("Enter true or false")
        return value
    if isinstance(original, int) and not isinstance(original, bool):
        return int(raw)
    if isinstance(original, float):
        return float(raw)
    if isinstance(original, (list, dict)):
        value = yaml.safe_load(raw)
        if not isinstance(value, type(original)):
            raise ValueError(f"Expected a YAML {type(original).__name__}")
        return value
    return raw


def _collect_documents(documents: dict, editors: dict) -> dict:
    result = yaml.safe_load(yaml.safe_dump(documents, sort_keys=False)) or {}
    for path, editor in editors.items():
        if editor[0] == "text":
            raw = editor[1].get("1.0", "end-1c")
        elif editor[0] == "bool":
            raw = editor[1].get()
        else:
            raw = editor[1].get()
        _set_path(result, path, _parse_value(raw, editor[2]))
    return result


# --- the Email tab: daily_report.email in config.yaml, its password in secrets.yaml ------------

EMAIL_PATH = ("daily_report", "email")
EMAIL_WHEN = {"always": "After every run",
              "problems": "Only when a stage failed or something logged an error"}
EMAIL_SECURITY = {"starttls": "STARTTLS", "ssl": "SSL/TLS", "none": "None (unencrypted)"}
SECURITY_PORTS = {"starttls": 587, "ssl": 465, "none": 25}


def _get_path(data: dict, path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def email_form(config: dict, secrets: dict) -> dict:
    """The Email tab's starting values, from config.yaml's daily_report.email and secrets.yaml's password."""
    from fff.cli import daily_report
    from fff.common import config as fff_config
    from fff.common.first_run import is_placeholder

    email = fff_config.deep_merge(daily_report.DEFAULTS["email"], _get_path(config, EMAIL_PATH) or {})
    password = _get_path(secrets, EMAIL_PATH + ("password",))
    sections = email.get("sections") or {}
    return {
        "enabled": bool(email.get("enabled")),
        "when": email.get("when") if email.get("when") in EMAIL_WHEN else "always",
        "to": ", ".join(daily_report.recipients(email)),
        "smtp_host": str(email.get("smtp_host") or ""),
        "smtp_port": str(email.get("smtp_port") or ""),
        "security": str(email.get("security") or "starttls").lower(),
        "username": str(email.get("username") or ""),
        "password": "" if is_placeholder(password) else str(password),
        "from": str(email.get("from") or ""),
        "subject": str(email.get("subject") or ""),
        "attach_report": bool(email.get("attach_report")),
        "sections": {key: bool(sections.get(key, True)) for key in daily_report.SECTIONS},
    }


def apply_email(config: dict, secrets: dict, form: dict) -> None:
    """Check the Email tab's values and write them into ``config`` and ``secrets``. Raises ValueError."""
    from fff.cli import daily_report
    from fff.common.first_run import is_placeholder

    to = daily_report.recipients({"to": form["to"]})
    host = form["smtp_host"].strip()
    if form["enabled"] and not (to and host):
        raise ValueError("Email: to send the daily report, enter an address in To and the SMTP server "
                         "(or untick 'Email the daily report').")
    bad = [address for address in to if "@" not in address]
    if bad:
        raise ValueError(f"Email: {', '.join(bad)} is not an email address.")
    security = form["security"]
    if security not in SECURITY_PORTS:
        raise ValueError(f"Email: security must be one of {', '.join(SECURITY_PORTS)}.")
    raw_port = str(form["smtp_port"]).strip()
    try:
        port = int(raw_port) if raw_port else SECURITY_PORTS[security]
    except ValueError:
        raise ValueError(f"Email: the port must be a number, such as {SECURITY_PORTS[security]}.") from None
    if not 0 < port < 65536:
        raise ValueError("Email: the port must be between 1 and 65535.")

    email = _get_path(config, EMAIL_PATH)
    if not isinstance(email, dict):
        _set_path(config, EMAIL_PATH, {})
        email = _get_path(config, EMAIL_PATH)
    email.update({
        "enabled": bool(form["enabled"]),
        "when": form["when"] if form["when"] in EMAIL_WHEN else "always",
        "to": to,
        "from": form["from"].strip(),
        "smtp_host": host,
        "smtp_port": port,
        "security": security,
        "username": form["username"].strip(),
        "subject": form["subject"].strip() or daily_report.DEFAULTS["email"]["subject"],
        "attach_report": bool(form["attach_report"]),
        "sections": {key: bool(form["sections"].get(key, True)) for key in daily_report.SECTIONS},
    })
    email.pop("password", None)  # never in config.yaml
    # An empty password field leaves the example's placeholder alone rather than writing ''.
    if form["password"] or not is_placeholder(_get_path(secrets, EMAIL_PATH + ("password",))):
        _set_path(secrets, EMAIL_PATH + ("password",), form["password"])


def save_documents(config_path: Path, secrets_path: Path, config: dict, secrets: dict) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8")
    secrets_path.write_text(yaml.safe_dump(secrets, sort_keys=False, allow_unicode=True), encoding="utf-8")
    restrict_to_owner(secrets_path)


def build(parent, config_path: str | Path | None = None) -> None:
    """Build the settings editor into ``parent`` (a manager ToolHost or a themed Tk root)."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    from fff.gui import host as tool_host
    from fff.gui.theme import PALETTE as palette

    config_path, secrets_path, config, secrets = load_documents(config_path)
    root = parent

    if not isinstance(root, tool_host.ToolHost):  # the manager shows its own heading
        ttk.Label(root, text="FurryFileFinagler Setup", style="Title.TLabel").pack(
            anchor="w", padx=18, pady=(16, 2))
        ttk.Label(root, text="Configure connections, folders, and credentials, then run the checks. "
                             "For the step-by-step guided setup, run 'fff setup --wizard'.",
                  style="Muted.TLabel").pack(
            anchor="w", padx=18, pady=(0, 12))

    notebook = ttk.Notebook(root)
    notebook.pack(fill="both", expand=True, padx=18)
    config_editors: dict[tuple[str, ...], tuple[str, Any, Any]] = {}
    secrets_editors: dict[tuple[str, ...], tuple[str, Any, Any]] = {}
    secret_entries = []
    show_secrets = tk.BooleanVar(value=False)

    def update_secret_visibility() -> None:
        mask = "" if show_secrets.get() else "*"
        for entry in secret_entries:
            entry.configure(show=mask)

    def new_tab(title: str):
        tab = ttk.Frame(notebook)
        notebook.add(tab, text=title)
        canvas = tk.Canvas(tab, highlightthickness=0, background=palette["page"])
        scrollbar = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        content = ttk.Frame(canvas, padding=18)
        content.bind("<Configure>", lambda event, c=canvas: c.configure(scrollregion=c.bbox("all")))
        canvas.create_window((0, 0), window=content, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        content.columnconfigure(1, weight=1)
        return content

    # Edited on their own tab (build_email_tab), so the generic tabs leave them out.
    own_tab = (EMAIL_PATH,)

    def add_document(title: str, document: dict, section_names: list[str], editors: dict,
                     secret: bool = False) -> None:
        content = new_tab(title)
        row = 0
        if secret:
            ttk.Checkbutton(content, text="Show credential values", variable=show_secrets,
                            command=update_secret_visibility).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(0, 10))
            row += 1
        for section_name in section_names:
            if section_name not in document:
                continue
            fields = [(path, value) for path, value in _flatten({section_name: document[section_name]})
                      if not any(path[:len(skip)] == skip for skip in own_tab)]
            if not fields:
                continue
            ttk.Label(content, text=section_name.replace("_", " ").title(),
                      style="Section.TLabel").grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(12, 4))
            row += 1
            for path, value in fields:
                key = path[-1].lower()
                field_label = path[-1].replace("_", " ").capitalize()
                ttk.Label(content, text=field_label).grid(
                    row=row, column=0, sticky="nw", padx=(0, 14), pady=6)
                ttk.Label(content, text=".".join(path), style="Muted.TLabel").grid(
                    row=row + 1, column=0, sticky="nw", padx=(0, 14), pady=(0, 6))
                if isinstance(value, bool):
                    variable = tk.BooleanVar(value=value)
                    ttk.Checkbutton(content, text="Enabled", variable=variable).grid(
                        row=row, column=1, sticky="w", pady=5)
                    editors[path] = ("bool", variable, value)
                elif isinstance(value, (list, dict)):
                    widget = tk.Text(content, height=min(max(len(_display_value(value).splitlines()), 2), 7),
                                     wrap="word", padx=8, pady=6, font="TkFixedFont")
                    widget.insert("1.0", _display_value(value))
                    widget.grid(row=row, column=1, rowspan=2, sticky="ew", pady=5)
                    editors[path] = ("text", widget, value)
                else:
                    sensitive = secret and key in {"password", "api_key", "login"}
                    widget = ttk.Entry(content, show="*" if sensitive and not show_secrets.get() else "")
                    widget.insert(0, _display_value(value))
                    widget.grid(row=row, column=1, rowspan=2, sticky="ew", pady=5)
                    editors[path] = ("entry", widget, value)
                    if sensitive:
                        secret_entries.append(widget)
                    if key.endswith(("directory", "folder")) or key == "directory":
                        def browse_folder(target=widget):
                            selected = filedialog.askdirectory(parent=root)
                            if selected:
                                target.delete(0, "end")
                                target.insert(0, selected)
                        ttk.Button(content, text="Browse…", style="Secondary.TButton",
                                   command=browse_folder).grid(row=row, column=2, rowspan=2,
                                                              padx=(8, 0), pady=5)
                row += 2

    def build_email_tab():
        """The Email tab; returns a function that reads its values (for apply_email)."""
        from fff.cli import daily_report

        form = email_form(config, secrets)
        content = new_tab("Email")
        content.columnconfigure(1, weight=0, minsize=360)
        row = 0

        def section(text: str) -> None:
            nonlocal row
            ttk.Label(content, text=text, style="Section.TLabel").grid(
                row=row, column=0, columnspan=3, sticky="w", pady=(16, 4))
            row += 1

        def field(label: str, widget, hint: str = "") -> None:
            nonlocal row
            ttk.Label(content, text=label).grid(row=row, column=0, sticky="w", padx=(0, 14), pady=(5, 0))
            widget.grid(row=row, column=1, sticky="ew", pady=(5, 0))
            row += 1
            if hint:
                ttk.Label(content, text=hint, style="Muted.TLabel").grid(
                    row=row, column=1, columnspan=2, sticky="w", pady=(1, 0))
                row += 1

        def entry(value: str, **options):
            widget = ttk.Entry(content, **options)
            widget.insert(0, value)
            return widget

        def choice(names: dict, value: str):
            variable = tk.StringVar(value=names[value] if value in names else next(iter(names.values())))
            box = ttk.Combobox(content, textvariable=variable, values=list(names.values()), state="readonly")
            return box, lambda: next(key for key, text in names.items() if text == variable.get())

        ttk.Label(content, text="When 'fff daily' finishes, email its report. The settings are saved to "
                                "config.yaml (daily_report.email) and the password to secrets.yaml.",
                  style="Muted.TLabel", wraplength=620, justify="left").grid(
            row=row, column=0, columnspan=3, sticky="w")
        row += 1
        enabled = tk.BooleanVar(value=form["enabled"])
        ttk.Checkbutton(content, text="Email the daily report", variable=enabled).grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(10, 0))
        row += 1
        when_box, when = choice(EMAIL_WHEN, form["when"])
        field("Send", when_box)
        to = entry(form["to"])
        field("To", to, "Separate addresses with commas.")

        section("Mail server")
        host = entry(form["smtp_host"])
        field("SMTP server", host, "For example smtp.gmail.com, smtp.office365.com or smtp.mail.yahoo.com.")
        security_box, security = choice(EMAIL_SECURITY, form["security"])
        field("Security", security_box)
        port = entry(form["smtp_port"], width=8)
        field("Port", port, "STARTTLS usually uses 587, SSL/TLS 465.")
        port.grid_configure(sticky="w")

        def security_changed(_event=None) -> None:  # follow the usual port unless one was typed in
            current = port.get().strip()
            if not current or current in {str(p) for p in SECURITY_PORTS.values()}:
                port.delete(0, "end")
                port.insert(0, str(SECURITY_PORTS[security()]))
        security_box.bind("<<ComboboxSelected>>", security_changed)

        username = entry(form["username"])
        field("Username", username, "Usually your full email address. Leave empty if the server needs no login.")
        password = entry(form["password"], show="" if show_secrets.get() else "*")
        secret_entries.append(password)
        field("Password", password, "Gmail, Outlook and Yahoo need an app password, not your account password.")
        ttk.Checkbutton(content, text="Show", variable=show_secrets, command=update_secret_visibility).grid(
            row=row - 2, column=2, sticky="w", padx=(8, 0), pady=(5, 0))
        sender = entry(form["from"])
        field("From", sender, "Leave empty to send from the username.")

        section("Message")
        subject = entry(form["subject"])
        field("Subject", subject, "{date}, {headline} and {environment} are filled in.")
        attach = tk.BooleanVar(value=form["attach_report"])
        ttk.Checkbutton(content, text="Attach the full report file", variable=attach).grid(
            row=row, column=1, columnspan=2, sticky="w", pady=(8, 0))
        row += 1

        section("What the email shows")
        boxes = ttk.Frame(content)
        boxes.grid(row=row, column=0, columnspan=3, sticky="w")
        row += 1
        shown = {}
        for index, (key, heading) in enumerate(daily_report.SECTIONS.items()):
            shown[key] = tk.BooleanVar(value=form["sections"][key])
            ttk.Checkbutton(boxes, text=heading, variable=shown[key]).grid(
                row=index // 2, column=index % 2, sticky="w", padx=(0, 24), pady=2)

        def values() -> dict:
            return {"enabled": enabled.get(), "when": when(), "to": to.get(), "smtp_host": host.get(),
                    "smtp_port": port.get(), "security": security(), "username": username.get(),
                    "password": password.get(), "from": sender.get(), "subject": subject.get(),
                    "attach_report": attach.get(), "sections": {k: v.get() for k, v in shown.items()}}

        section("Check the settings")
        test_row = ttk.Frame(content)
        test_row.grid(row=row, column=0, columnspan=3, sticky="w")
        row += 1
        test_button = ttk.Button(test_row, text="Save and send a test email", style="Secondary.TButton")
        test_button.pack(side="left")
        status = ttk.Label(content, text="Sends the newest daily report (or a short test message if there is "
                                         "none yet), even with emailing switched off.",
                           style="Muted.TLabel", wraplength=620, justify="left")
        status.grid(row=row, column=0, columnspan=3, sticky="w", pady=(6, 0))

        def send_test() -> None:
            if collect_and_save() is None:
                return
            test_button.configure(state="disabled")
            status.configure(text="Sending…", style="Muted.TLabel")

            def done(result) -> None:
                test_button.configure(state="normal")
                status.configure(text=str(result), style="Error.TLabel" if "FAILED" in str(result) else "Ok.TLabel")

            def failed(exc) -> None:
                test_button.configure(state="normal")
                status.configure(text=f"FAILED: {exc}", style="Error.TLabel")

            tool_host.run_in_background(content, daily_report.send_test, done, failed)

        test_button.configure(command=send_test)
        return values

    add_document("Connections", config, ["environment", "test_paths_root", "database", "databases", "e621"],
                 config_editors)
    add_document("Source Search", config, ["fluffle"], config_editors)
    add_document("Archive", config, ["archive"], config_editors)
    add_document("Library Sorting", config, ["sorter"], config_editors)
    email_values = build_email_tab()
    add_document("Credentials", secrets, list(secrets), secrets_editors, secret=True)
    extra_sections = [key for key in config if key not in {
        "environment", "test_paths_root", "database", "databases", "e621", "fluffle", "archive", "sorter"}]
    if extra_sections:
        add_document("More Settings", config, extra_sections, config_editors)

    results = tk.Text(root, height=9, state="disabled", wrap="word", font="TkFixedFont", padx=8, pady=6)
    results.pack(fill="x", padx=18, pady=(10, 4))
    include_db = tk.BooleanVar(value=False)
    ttk.Checkbutton(root, text="Include read-only database connectivity checks", variable=include_db).pack(
        anchor="w", padx=18)

    def report(lines: list[str]) -> None:
        results.configure(state="normal")
        results.delete("1.0", "end")
        results.insert("end", "\n".join(lines))
        results.configure(state="disabled")

    def collect_and_save() -> tuple[dict, dict] | None:
        try:
            saved_config = _collect_documents(config, config_editors)
            saved_secrets = _collect_documents(secrets, secrets_editors)
            apply_email(saved_config, saved_secrets, email_values())
            save_documents(config_path, secrets_path, saved_config, saved_secrets)
            from fff.common import config as fff_config
            fff_config.load(config_path, secrets_path, reload=True)
            return saved_config, saved_secrets
        except (OSError, ValueError, yaml.YAMLError) as exc:
            messagebox.showerror("Setup", str(exc), parent=root)
            return None

    def save() -> None:
        if collect_and_save() is not None:
            report([f"Saved {config_path}", f"Saved {secrets_path}"])

    def run_checks() -> None:
        loaded = collect_and_save()
        if loaded is None:
            return
        from fff.cli import doctor
        from fff.common import config as fff_config

        cfg, secret_values = loaded
        cfg = fff_config.deep_merge(cfg, secret_values)
        problems = 0
        lines = ["Python packages"]
        for name, status in doctor.check_modules():
            lines.append(f"  {status}: {name}")
            problems += status.startswith(doctor.MISSING)
        lines.append("\nConfigured folders")
        seen = set()
        for label, folder in doctor.configured_directories(cfg):
            if (label, folder) in seen:
                continue
            seen.add((label, folder))
            exists = Path(folder).exists()
            lines.append(f"  {'OK' if exists else 'MISSING'}: {folder} [{label}]")
            problems += not exists
        if include_db.get():
            lines.append("\nDatabases")
            for module, name, status in doctor.check_databases(cfg):
                lines.append(f"  {module}: {name}: {status}")
                problems += not status.startswith(doctor.OK)
            schema_problems = [line for line in doctor.check_schema() if not line.startswith("run ")]
            lines.extend(f"  {line}" for line in schema_problems)
            if not schema_problems:
                lines.append("  Every table FFF uses exists.")
            problems += len(schema_problems)
        lines.append(f"\n{problems} problem(s) found." if problems else "\nAll checks passed.")
        report(lines)

    buttons = ttk.Frame(root, padding=(18, 6, 18, 16))
    buttons.pack(fill="x")
    ttk.Button(buttons, text="Save settings", style="Primary.TButton", command=save).pack(side="left")
    ttk.Button(buttons, text="Save and run checks", style="Secondary.TButton", command=run_checks).pack(
        side="left", padx=8)
    ttk.Button(buttons, text="Close", style="Secondary.TButton",
               command=lambda: tool_host.close(root)).pack(side="right")


def main(config_path: str | Path | None = None) -> int:
    import tkinter as tk

    from fff.gui import theme

    try:
        load_documents(config_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"Could not load setup configuration: {exc}")
        return 2

    root = tk.Tk()
    root.title("FurryFileFinagler Setup")
    root.geometry("1100x780")
    root.minsize(820, 600)
    theme.apply(root)
    build(root, config_path)
    from fff.common import consent

    root.after(300, lambda: consent.ask_in_dialog(consent.BROWSER_COOKIES, parent=root))
    root.mainloop()
    return 0