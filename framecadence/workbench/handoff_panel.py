"""Desktop panel for cut-handoff programme/source timecode pairs.

``HandoffWindow`` is the desktop face of :mod:`framecadence.handoff`.  It reads
a handoff sheet (JSON or CSV), runs every pair through the **live** Workbench
Session project — the same :class:`~framecadence.conform.mapping.Timeline` and
raster render used by the frame-by-frame bench — and presents, per row:

* the verdict and whether a reference may be issued;
* every retained programme/source window (drop-jump flanks and range edges);
* the per-native-field address and row-band checks for mixed fields;
* the cell the programme actually used when the written pair disagrees.

"Show pair in bench" moves the existing two-panel Workbench to the row's
programme frame, so the handoff evidence and the frame-by-frame review stay on
the same conform.
"""

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ..handoff import (
    INVALID,
    MATCH,
    MISMATCH,
    OUT_OF_RANGE,
    issue_pair_reference,
    load_handoff,
    verify_handoff,
    write_report,
)

STATUS_LABELS = {
    MATCH: "MATCH",
    MISMATCH: "MISMATCH",
    OUT_OF_RANGE: "OUT OF RANGE",
    INVALID: "INVALID",
}

_TREE_COLUMNS = ("id", "kind", "program_tc", "source_pair", "status", "issue", "actual")
_TREE_HEADINGS = {
    "id": "Row",
    "kind": "Kind",
    "program_tc": "Programme 29.97 TC",
    "source_pair": "Source reel / TC",
    "status": "Verdict",
    "issue": "Reference",
    "actual": "Cell the programme actually used",
}
_TREE_WIDTHS = {"id": 175, "kind": 62, "program_tc": 120, "source_pair": 185,
                "status": 112, "issue": 74, "actual": 360}


class HandoffWindow:
    """A non-modal handoff-check window attached to a :class:`Workbench`."""

    def __init__(self, bench):
        self.bench = bench
        self.root = bench.root
        self.sheet = None
        self.report = None
        self.results = []
        self.sheet_path = tk.StringVar(value="No sheet loaded.")
        self.summary = tk.StringVar(value="Open a cut handoff sheet (JSON or CSV) to check its pairs.")
        self.status = tk.StringVar(value="")

        self.window = tk.Toplevel(self.root)
        self.window.title("FrameCadence · Handoff pair check")
        self.window.geometry("1120x780")
        self.window.minsize(940, 620)
        self.window.configure(bg="#edf0ed")
        self.window.transient(self.root)

        shell = ttk.Frame(self.window, padding=(12, 10))
        shell.pack(fill="both", expand=True)
        self._build_toolbar(shell)
        ttk.Label(shell, textvariable=self.sheet_path, anchor="w").pack(fill="x", pady=(8, 0))
        ttk.Label(shell, textvariable=self.summary, anchor="w", wraplength=1060,
                  font=("TkDefaultFont", 10, "bold")).pack(fill="x", pady=(3, 6))
        self._build_row_tree(shell)
        self._build_detail(shell)
        ttk.Label(shell, textvariable=self.status, anchor="w", wraplength=1060).pack(
            fill="x", pady=(6, 0))

        self.tree.bind("<<TreeviewSelect>>", self.show_detail)
        self._set_buttons(None)
        self._write_detail([
            ("Open a handoff sheet with “Open sheet…”.", "h"),
            ("", None),
            ("Each row pairs a programme 29.97 drop-frame clock with a source-reel clock. "
             "The checker resolves both codes into windows — a skipped drop label keeps both "
             "flanks and an out-of-range code keeps the written window plus the nearest edge — "
             "then compares the claimed source against the native fields the programme sample "
             "really consumes. Mixed-field frames are checked field by field. 补行 rows are "
             "checked in isolation and never act as an alternative source for another row.",
             "muted"),
        ])

    # ------------------------------------------------------------------ layout

    def _build_toolbar(self, parent):
        bar = ttk.Frame(parent)
        bar.pack(fill="x")
        self.open_button = ttk.Button(bar, text="Open sheet…", command=self.open_sheet_dialog)
        self.open_button.pack(side="left", padx=(0, 4))
        self.run_button = ttk.Button(bar, text="Run check", command=self.run_check)
        self.run_button.pack(side="left", padx=4)
        self.show_button = ttk.Button(bar, text="Show pair in bench", command=self.show_in_bench)
        self.show_button.pack(side="left", padx=4)
        self.issue_button = ttk.Button(bar, text="Issue reference…", command=self.issue_selected)
        self.issue_button.pack(side="left", padx=4)
        self.export_button = ttk.Button(bar, text="Export report…", command=self.export_report_dialog)
        self.export_button.pack(side="left", padx=4)
        ttk.Button(bar, text="Close", command=self.window.destroy).pack(side="right")

    def _build_row_tree(self, parent):
        frame = ttk.LabelFrame(parent, text="Handoff rows", padding=6)
        frame.pack(fill="x")
        self.tree = ttk.Treeview(frame, columns=_TREE_COLUMNS, show="headings",
                                 selectmode="browse", height=8)
        for column in _TREE_COLUMNS:
            self.tree.heading(column, text=_TREE_HEADINGS[column])
            self.tree.column(column, width=_TREE_WIDTHS[column], anchor="w" if column in
                             ("id", "program_tc", "source_pair", "actual") else "center",
                             stretch=True)
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.tree.pack(fill="x", expand=True)
        self.tree.tag_configure(MATCH, foreground="#1b7a43")
        self.tree.tag_configure(MISMATCH, foreground="#b42318")
        self.tree.tag_configure(OUT_OF_RANGE, foreground="#9a6700")
        self.tree.tag_configure(INVALID, foreground="#667085")

    def _build_detail(self, parent):
        frame = ttk.LabelFrame(parent, text="Evidence · retained windows, native fields and verdict",
                               padding=6)
        frame.pack(fill="both", expand=True, pady=(8, 0))
        self.detail = tk.Text(frame, wrap="word", height=20, borderwidth=0,
                              background="#fbfcfb", foreground="#172129",
                              font=("TkFixedFont", 9), padx=8, pady=6, spacing1=1)
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.detail.yview)
        self.detail.configure(yscrollcommand=scrollbar.set, state="disabled")
        scrollbar.pack(side="right", fill="y")
        self.detail.pack(fill="both", expand=True)
        self.detail.tag_configure("h", font=("TkDefaultFont", 10, "bold"), spacing1=3)
        self.detail.tag_configure("ok", foreground="#1b7a43")
        self.detail.tag_configure("bad", foreground="#b42318")
        self.detail.tag_configure("muted", foreground="#47565b")

    # -------------------------------------------------------------- sheet flow

    def open_sheet_dialog(self):
        path = filedialog.askopenfilename(
            parent=self.window,
            title="Open cut handoff sheet",
            filetypes=[("Handoff sheets", "*.json *.csv"),
                       ("FrameCadence handoff JSON", "*.json"),
                       ("CSV handoff sheet", "*.csv"),
                       ("All files", "*.*")])
        if path:
            self.load_sheet(Path(path))

    def load_sheet(self, path):
        try:
            sheet = load_handoff(path)
        except (OSError, ValueError) as error:
            messagebox.showerror("Handoff sheet", f"Cannot read {path}:\n{error}",
                                 parent=self.window)
            self.status.set(f"Sheet not loaded: {error}")
            return False
        self.sheet = sheet
        self.sheet_path.set(f"Sheet: {path}")
        self.run_check()
        return True

    def run_check(self):
        if self.sheet is None:
            return
        project = self.bench.session.project
        try:
            report = verify_handoff(project, self.sheet)
        except ValueError as error:
            self.report = None
            self.results = []
            self.tree.delete(*self.tree.get_children())
            self.summary.set(f"Sheet cannot be checked against the open programme "
                             f"“{project.title}”: {error}")
            self._write_detail([("The sheet and the open Workbench project do not match.", "bad"),
                                ("", None), (str(error), None)])
            self._set_buttons(None)
            self.status.set("Project/sheet mismatch. Open the matching project in the bench and run again.")
            messagebox.showerror("Handoff check", str(error), parent=self.window)
            return
        self.report = report
        self.results = list(report.results)
        self._fill_tree()
        counts = report.counts
        self.summary.set(
            f"{report.sheet.title}  →  {report.project_title}   ·   {counts['total']} rows: "
            f"{counts[MATCH]} matched · {counts[MISMATCH]} mismatch · "
            f"{counts[OUT_OF_RANGE]} out of range · {counts[INVALID]} invalid · "
            f"{counts['supplement']} 补行 kept separate")
        self.status.set("Check complete. Select a row to inspect both retained windows and every field.")
        if self.results:
            preferred = next((index for index, result in enumerate(self.results)
                               if result.status == MATCH), 0)
            iid = str(preferred)
            self.tree.selection_set(iid)
            self.tree.focus(iid)
            self.tree.see(iid)
            self.show_detail()

    def _fill_tree(self):
        self.tree.delete(*self.tree.get_children())
        for index, result in enumerate(self.results):
            actual = result.actual
            actual_text = actual.brief() if actual is not None else ""
            if len(actual_text) > 150:
                actual_text = actual_text[:147] + "…"
            kind_text = "补行" if result.supplementary else "entry"
            self.tree.insert(
                "", "end", iid=str(index), tags=(result.status,),
                values=(result.row.id, kind_text, result.row.program_tc,
                        f"{result.row.source_reel}  {result.row.source_tc}",
                        STATUS_LABELS[result.status],
                        "yes" if result.reference_allowed else "—",
                        actual_text))

    def selected_result(self):
        selection = self.tree.selection()
        if not selection:
            return None
        return self.results[int(selection[0])]

    # ----------------------------------------------------------------- detail

    def _set_buttons(self, result):
        can_issue = result is not None and result.reference_allowed
        can_show = result is not None and self._has_program_frame(result)
        self.issue_button.state(["!disabled"] if can_issue else ["disabled"])
        self.show_button.state(["!disabled"] if can_show else ["disabled"])
        self.export_button.state(["!disabled"] if self.report is not None else ["disabled"])

    @staticmethod
    def _has_program_frame(result):
        if result.matched is not None:
            return True
        if result.actual is not None:
            return True
        return any(window.in_bounds for window in result.program_windows)

    def show_detail(self, event=None):
        result = self.selected_result()
        self._set_buttons(result)
        if result is None:
            return
        lines = []
        kind_label = "补行 (supplementary, isolated)" if result.supplementary else "entry (正行)"
        allowed = "YES — reference may be issued for this pair" if result.reference_allowed \
            else "NO — no reference for this pair"
        lines.append((f"Row {result.row.id}   [{kind_label}]   "
                      f"status: {STATUS_LABELS[result.status]}   ·   {allowed}", "h"))
        lines.append((f"Written pair: programme {result.row.program_tc}   ·   "
                      f"source reel {result.row.source_reel} {result.row.source_tc}", None))
        if result.row.note:
            lines.append((f"Sheet note: {result.row.note}", "muted"))
        lines.append(("", None))
        lines.append(("Verdict message:", "h"))
        lines.append((result.message, None))
        if result.error:
            lines.append((f"Read error: {result.error}", "bad"))

        lines.append(("", None))
        lines.append(("Retained programme windows:", "h"))
        if not result.program_windows:
            lines.append(("  (none — the programme code could not be parsed)", "bad"))
        for index, window in enumerate(result.program_windows):
            tag = "ok" if window.in_bounds else "bad"
            lines.append((f"  [{index}] {window.tc_text}  →  programme frame {window.frame}   "
                          f"({window.reason}; {'in range' if window.in_bounds else 'OUT OF RANGE'})",
                          tag))

        lines.append(("", None))
        lines.append(("Retained source windows:", "h"))
        if not result.source_windows:
            lines.append(("  (none — the source reel could not be resolved)", "bad"))
        for index, window in enumerate(result.source_windows):
            if window.resolvable and window.fields:
                fields_text = " / ".join(
                    f"{field.parity} tick {field.unit} film {field.frame} take {field.occurrence}"
                    + (" (synthetic tail fill)" if field.synthetic else "")
                    for field in window.fields)
            elif window.resolvable:
                fields_text = f"progressive film frame {window.frame}"
            else:
                fields_text = f"native tick {window.unit} cannot be resolved outside the reel"
            tag = "ok" if window.in_bounds else "bad"
            lines.append((f"  [{index}] {window.tc_text}  reel {window.reel_id} → "
                          f"cursor {window.cursor} native ticks (unit {window.unit})   "
                          f"({window.reason}; {'resolvable' if window.resolvable else 'unresolved'})",
                          tag))
            lines.append((f"        fields: {fields_text}", None))

        if result.comparisons:
            lines.append(("", None))
            lines.append((f"Window-pair comparisons — {len(result.comparisons)} pair(s) checked:", "h"))
            for comparison in result.comparisons:
                head = (f"  P[{comparison.program_index}] × S[{comparison.source_index}]   "
                        f"reel {'✓' if comparison.reel_matches else '✗'}   "
                        f"native fields {'✓' if comparison.fields_match else '✗'}   "
                        f"raster rows {'✓' if comparison.pixels_match else '✗'}   →   "
                        f"{'MATCH' if comparison.matched else 'no match'}")
                lines.append((head, "ok" if comparison.matched else "bad"))
                for check in comparison.field_checks:
                    if check.claimed_present:
                        address = (f"claimed {check.claimed_parity} unit {check.claimed_unit} "
                                   f"film {check.claimed_frame}")
                        address_mark = "✓" if check.fields_match else "✗"
                        band_mark = "✓" if check.pixels_match else "✗"
                        check_tag = "ok" if (check.fields_match and check.pixels_match) else "bad"
                        tail = " · tail fill" if check.synthetic else ""
                        lines.append((
                            f"      {check.parity:<11} actual {check.rows:<11} "
                            f"unit {check.unit:<4} film {check.frame:<3} take {check.occurrence}{tail} "
                            f"| {address} | address {address_mark} · row-bands {band_mark}",
                            check_tag))
                    else:
                        lines.append((f"      {check.parity} — no claimed field of this parity "
                                      f"exists in the source window", "bad"))
                if comparison.note:
                    lines.append((f"      note: {comparison.note}", "muted"))

        if result.actual is not None:
            actual = result.actual
            lines.append(("", None))
            lines.append(("Cell the programme actually used:", "h"))
            lines.append((f"  programme frame {actual.program_frame} ({actual.shot_id}) · "
                          f"reel {actual.reel_id} · cursor {actual.cursor} native ticks", None))
            lines.append((f"  {actual.brief()}", None))
            clock = actual.source_tc or "/".join(actual.source_tc_nearby) or "unaligned address"
            edge = "  (nearest in-range edge)" if actual.nearest else ""
            lines.append((f"  corresponding 29.97 source clock: {clock}{edge}", "ok"))
            lines.append((f"  assembled raster sha256: {actual.raster_sha256[:16]}…", "muted"))
        self._write_detail(lines)

    def _write_detail(self, lines):
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        for text, tag in lines:
            if tag:
                self.detail.insert("end", text + "\n", tag)
            else:
                self.detail.insert("end", text + "\n")
        self.detail.configure(state="disabled")
        self.detail.yview_moveto(0.0)

    # -------------------------------------------------------------- actions

    def target_program_frame(self, result):
        if result.matched is not None:
            return result.matched["program_frame"]
        if result.actual is not None:
            return result.actual.program_frame
        in_bounds = [window.frame for window in result.program_windows if window.in_bounds]
        return in_bounds[0] if in_bounds else None

    def show_in_bench(self):
        result = self.selected_result()
        if result is None:
            return
        frame = self.target_program_frame(result)
        if frame is None:
            messagebox.showinfo("Show pair in bench",
                               "This row has no in-range programme window to display.",
                               parent=self.window)
            return
        self.bench.seek(frame)
        self.bench.root.deiconify()
        self.bench.root.lift()
        self.status.set(f"Bench moved to programme frame {frame} "
                        f"({self.bench.session.sample.shot_id}); the two review panels and field "
                        f"table show the same conform the check used.")

    def issue_selected(self):
        result = self.selected_result()
        if result is None:
            return
        if not result.reference_allowed or result.matched is None:
            messagebox.showwarning(
                "Issue reference",
                "A programme reference may be issued only when the pair matches at the native "
                "field and raster level. Select a MATCH row.", parent=self.window)
            return
        path = filedialog.asksaveasfilename(
            parent=self.window,
            title="Issue programme reference for this pair",
            defaultextension=".zip",
            initialfile=f"{result.row.id}-reference.zip",
            filetypes=[("FrameCadence reference ZIP", "*.zip")])
        if not path:
            return
        try:
            issue_pair_reference(path, self.bench.session.project, result)
        except (OSError, ValueError) as error:
            messagebox.showerror("Issue reference", str(error), parent=self.window)
            self.status.set(f"Reference not issued: {error}")
            return
        self.status.set(f"Reference issued: {path} — standard reference package with the handoff "
                        f"pair evidence; open it with “Inspect reference…”.")

    def export_report_dialog(self):
        if self.report is None:
            return
        path = filedialog.asksaveasfilename(
            parent=self.window,
            title="Export handoff report",
            defaultextension=".json",
            initialfile="handoff-report.json",
            filetypes=[("JSON report", "*.json"), ("CSV report", "*.csv")])
        if not path:
            return
        try:
            write_report(path, self.report)
        except OSError as error:
            messagebox.showerror("Export report", str(error), parent=self.window)
            return
        self.status.set(f"Report written: {path}")
