"""Live Tk flow for the Handoff check window, under Xvfb or a real display.

Run from the repository root::

    xvfb-run -a -s '-screen 0 1280x900x24' \\
        python3 -B -m unittest tests.handoff_flow -v
"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import patch

from framecadence.desktop import Workbench
from framecadence.exchange import load_project, read_reference
from framecadence.handoff import REPORT_SCHEMA
from framecadence.session import Session

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
STATION = EXAMPLES / "station.json"
SHEET = EXAMPLES / "handoff-check.json"


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def click(root, text):
    button = next(widget for widget in descendants(root)
                  if widget.winfo_class() == "TButton" and widget.cget("text") == text)
    button.invoke()
    root.update()


class HandoffFlow(unittest.TestCase):
    def test_open_sheet_inspect_bench_and_issue_reference(self):
        root = tk.Tk()
        try:
            bench = Workbench(root, Session(load_project(STATION)))
            root.update()

            click(root, "Handoff check…")
            panel = bench.handoff_window
            self.assertIsNotNone(panel)
            root.update()
            self.assertTrue(panel.window.winfo_viewable())

            with patch("framecadence.workbench.handoff_panel.filedialog.askopenfilename",
                       return_value=str(SHEET)):
                click(root, "Open sheet…")

            rows = panel.tree.get_children()
            self.assertEqual(len(rows), 6)
            self.assertIn("6 rows", panel.summary.get())
            self.assertIn("补行", panel.summary.get())
            self.assertEqual([panel.tree.item(iid, "values")[4] for iid in rows],
                             ["MATCH", "MISMATCH", "MATCH", "OUT OF RANGE",
                              "OUT OF RANGE", "MATCH"])

            # The trap row: detail exposes the field-level nuance and the real clock.
            panel.tree.selection_set("1")
            panel.tree.event_generate("<<TreeviewSelect>>")
            root.update()
            detail = panel.detail.get("1.0", "end")
            self.assertIn("does not match the conform", detail)
            self.assertIn("top tick 2 film 1 take 1", detail)
            self.assertIn("address ✗ · row-bands ✓", detail)
            self.assertIn("Cell the programme actually used", detail)
            self.assertIn("00:00:00:02", detail)
            self.assertIn("disabled", str(panel.issue_button.state()))
            self.assertNotIn("disabled", str(panel.show_button.state()))

            # The drop-jump row retains both flanks and blocks issuance.
            panel.tree.selection_set("3")
            panel.tree.event_generate("<<TreeviewSelect>>")
            root.update()
            detail = panel.detail.get("1.0", "end")
            self.assertIn("drop-before", detail)
            self.assertIn("drop-after", detail)
            self.assertIn("1799", detail)
            self.assertIn("disabled", str(panel.issue_button.state()))

            # The matching mixed-field row drives the existing bench to frame 2.
            panel.tree.selection_set("0")
            panel.tree.event_generate("<<TreeviewSelect>>")
            root.update()
            self.assertNotIn("disabled", str(panel.issue_button.state()))
            click(root, "Show pair in bench")
            self.assertEqual(bench.session.cursor, 2)
            self.assertEqual(bench.go_to.get(), "2")
            field_rows = [bench.fields.item(item, "values")
                          for item in bench.fields.get_children()]
            self.assertEqual([(row[0], int(row[2])) for row in field_rows],
                             [("top", 1), ("bottom", 2)])

            with TemporaryDirectory() as scratch:
                scratch = Path(scratch)
                package = scratch / "H01-reference.zip"
                report_path = scratch / "handoff-report.json"

                with patch("framecadence.workbench.handoff_panel.filedialog.asksaveasfilename",
                           return_value=str(package)):
                    click(root, "Issue reference…")
                self.assertTrue(package.exists())
                record, _image = read_reference(package)
                self.assertEqual(record["schema"], "framecadence.reference/1")
                self.assertEqual(record["handoff"]["row_id"], "H01-mixed-canopy")
                self.assertEqual(record["handoff"]["verdict"], "match")

                with patch("framecadence.workbench.handoff_panel.filedialog.asksaveasfilename",
                           return_value=str(report_path)):
                    click(root, "Export report…")
                self.assertTrue(report_path.exists())
                report = json.loads(report_path.read_text(encoding="utf-8"))
                self.assertEqual(report["schema"], REPORT_SCHEMA)
                self.assertEqual(report["counts"]["match"], 3)
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
