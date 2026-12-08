"""Daily reports: what each 'fff daily' run did, newest first.

Run as 'fff gui daily-reports' or from the FFF Manager. The list shows every report still kept
(daily_report.keep_days); selecting one shows its summary, and Open full report (or a
double-click) opens the whole report, with every file moved, renamed, copied and deleted, in
the web browser. The reports are written by 'fff daily' (see fff/cli/daily_report.py).
"""
from __future__ import annotations

import logging
import os
import tkinter as tk
import webbrowser
from datetime import datetime
from tkinter import ttk

from fff.cli import daily_report
from fff.gui import host as tool_host, theme

logger = logging.getLogger(__name__)


def _load_all():
    """Off the Tk thread: every kept report, newest first, as (json path, report, totals)."""
    rows = []
    for path in daily_report.list_reports():
        try:
            report = daily_report.load(path)
        except (OSError, ValueError) as exc:
            logger.warning(f"Could not read daily report {path}: {exc}")
            continue
        rows.append((path, report, daily_report.totals(report)))
    return rows


class DailyReportsApp:
    COLUMNS = (("started", "Started", 140), ("result", "Result", 150), ("moved", "Moved/renamed", 105),
               ("deleted", "Deleted", 70), ("errors", "Errors", 60), ("warnings", "Warnings", 70))

    def __init__(self, host, rows):
        self.host, self.rows = host, {}
        p = theme.PALETTE
        outer = ttk.Frame(host, padding=(18, 14))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)

        head = ttk.Frame(outer)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        head.columnconfigure(0, weight=1)
        ttk.Label(head, text="Daily reports", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        keep = daily_report.settings()["keep_days"]
        kept = f"Reports are kept for {keep} days" if keep else "Reports are kept until you delete them"
        ttk.Label(head, text=f"{kept} (daily_report.keep_days in config.yaml). Double-click a report to open it.",
                  style="Muted.TLabel").grid(row=1, column=0, sticky="w")
        buttons = ttk.Frame(head)
        buttons.grid(row=0, column=1, rowspan=2, sticky="e")
        self.open_button = ttk.Button(buttons, text="Open full report", style="Primary.TButton",
                                      command=self.open_selected, state="disabled")
        self.open_button.pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="Open folder", command=self.open_folder).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="Refresh", command=self.refresh).pack(side="left")

        panes = ttk.PanedWindow(outer, orient="horizontal")
        panes.grid(row=1, column=0, sticky="nsew")
        left = ttk.Frame(panes)
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(left, columns=[c[0] for c in self.COLUMNS], show="headings", selectmode="browse")
        for key, title, width in self.COLUMNS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w" if key in ("started", "result") else "e", stretch=False)
        scroll = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.tag_configure("failed", foreground=p["error"])
        self.tree.tag_configure("problems", foreground=p["warning"])
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_selected())
        self.tree.bind("<Double-1>", lambda e: self.open_selected())
        panes.add(left, weight=2)

        right = ttk.Frame(panes, padding=(10, 0, 0, 0))
        right.rowconfigure(0, weight=1)
        right.columnconfigure(0, weight=1)
        self.text = tk.Text(right, wrap="none", font=theme.mono(9), background=p["surface"], foreground=p["ink"],
                            relief="flat", borderwidth=0, padx=10, pady=8, state="disabled")
        text_y = ttk.Scrollbar(right, orient="vertical", command=self.text.yview)
        text_x = ttk.Scrollbar(right, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=text_y.set, xscrollcommand=text_x.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        text_y.grid(row=0, column=1, sticky="ns")
        text_x.grid(row=1, column=0, sticky="ew")
        panes.add(right, weight=3)

        self.fill(rows)

    def fill(self, rows) -> None:
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        for path, report, t in rows:
            failed = t["stages"] - t["stages_ok"]
            result = f"{failed} stage(s) failed" if failed else f"{t['stages_ok']}/{t['stages']} stages OK"
            tag = "failed" if failed else ("problems" if t["errors"] or t["failed"] else "")
            started = datetime.fromisoformat(report["started"])
            iid = self.tree.insert("", "end", tags=(tag,), values=(
                f"{started:%Y-%m-%d %H:%M}" + (" (test)" if report.get("environment") == "test" else ""), result,
                f"{t['move'] + t['rename']:,}", f"{t['delete'] + t['recycle'] + t['delete folder']:,}",
                f"{t['errors']:,}", f"{t['warnings']:,}"))
            self.rows[iid] = (path, report)
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])
            self.tree.focus(children[0])
        else:
            self._set_text("No daily reports yet.\n\n'fff daily' writes one when it finishes "
                           "(Overview > Run daily workflow, or the scheduled run).")
            self.open_button.configure(state="disabled")

    def _set_text(self, text: str) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.configure(state="disabled")

    def selected(self):
        selection = self.tree.selection()
        return self.rows.get(selection[0]) if selection else None

    def show_selected(self) -> None:
        chosen = self.selected()
        if not chosen:
            return
        path, report = chosen
        self._set_text(daily_report.summary_text(report))
        self.open_button.configure(state="normal" if path.with_suffix(".html").exists() else "disabled")

    def open_selected(self) -> None:
        chosen = self.selected()
        if chosen:
            page = chosen[0].with_suffix(".html")
            if page.exists():
                webbrowser.open(page.resolve().as_uri())

    def open_folder(self) -> None:
        folder = daily_report.report_dir()
        folder.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(folder)  # noqa: S606 - opens Explorer on our own log folder
        else:
            webbrowser.open(folder.resolve().as_uri())

    def refresh(self) -> None:
        tool_host.run_in_background(self.host, _load_all, self.fill,
                                    lambda exc: self._set_text(f"Could not read the reports: {exc}"))


def build(host):
    """Read the reports in the background, then show the tool inside ``host`` (ToolHost or Tk root)."""
    loading = tool_host.message_panel(host, "Loading daily reports", "Reading logs/daily...", busy=True)

    def failed(exc):
        loading.destroy()
        logger.error("Daily reports could not load: %s", exc)
        tool_host.message_panel(host, "Daily reports could not load", str(exc), tone="warning",
                                actions=(("Close", lambda: tool_host.close(host)),))

    def ready(rows):
        loading.destroy()
        host._daily_reports_app = DailyReportsApp(host, rows)  # keep a reference for the tool's lifetime

    tool_host.run_in_background(host, _load_all, ready, failed)


def main(argv=None):  # argv is ignored (no options); lets the CLI call it uniformly
    root = tk.Tk()
    theme.apply(root)
    root.title("Daily Reports")
    root.geometry("1280x760")
    build(root)
    root.mainloop()


if __name__ == "__main__":
    main()
