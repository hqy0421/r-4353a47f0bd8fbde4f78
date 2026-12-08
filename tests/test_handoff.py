"""Tests for the cut-handoff pair checker and 29.97 drop-frame arithmetic.

Run headless::

    python3 -B -m unittest tests.test_handoff -v

The shipped ``examples/handoff-check.json`` sheet is the worked six-row
fixture covering a mixed-field match, the locatable-but-wrong panel trap,
a progressive rate mapping, a drop-jump code, a source out-of-range code
and an isolated 补行 supplement.
"""

import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from contextlib import redirect_stdout

from framecadence.conform.timecode import (
    BLOCK_FRAMES,
    df_label,
    index_of,
    jump_windows,
    parse_timecode,
)
from framecadence.exchange import load_project, read_reference
from framecadence.handoff import (
    MATCH,
    MISMATCH,
    OUT_OF_RANGE,
    INVALID,
    SCHEMA,
    REPORT_SCHEMA,
    check_pair,
    csv_safe,
    decode_handoff,
    handoff_from_csv,
    issue_pair_reference,
    load_handoff,
    main as handoff_main,
    normalize_kind,
    report_csv,
    report_text,
    verify_handoff,
    write_report,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
STATION = EXAMPLES / "station.json"
SHEET = EXAMPLES / "handoff-check.json"
GATE = EXAMPLES / "gate-check.json"


def load_example_report():
    project = load_project(STATION)
    sheet = load_handoff(SHEET)
    return project, sheet, verify_handoff(project, sheet)


class TimecodeArithmeticTests(unittest.TestCase):
    def test_known_drop_indices_and_flanks(self):
        self.assertEqual(index_of(0, 0, 0, 0), 0)
        self.assertEqual(parse_timecode("00:00:00:02").frame_index, 2)
        # Minute 1 is a dropping minute: labels :00 and :01 do not exist.
        self.assertEqual(parse_timecode("00:01:00:00").frame_index, 1798)
        self.assertEqual(jump_windows("00:01:00:00"),
                         ((1799, "drop-before"), (1800, "drop-after")))
        self.assertEqual(df_label(1799), "00:00:59:29")
        self.assertEqual(df_label(1800), "00:01:00:02")
        # The eleventh minute skips the same two labels; flanks at 19781/19782.
        self.assertEqual(jump_windows("00:11:00:01"),
                         ((19781, "drop-before"), (19782, "drop-after")))
        # Every tenth minute is NOT dropped: 18 blocks of 18 frames corrected.
        self.assertEqual(parse_timecode("00:10:00:00").frame_index, 17982)
        self.assertEqual(jump_windows("00:10:00:00"), ((17982, "canonical"),))
        self.assertEqual(df_label(17982), "00:10:00:00")
        self.assertEqual(BLOCK_FRAMES, 17982)

    def test_label_index_roundtrip_exhaustive_through_two_blocks(self):
        for index in range(0, 20001):
            label = df_label(index)
            self.assertEqual(parse_timecode(label).frame_index, index,
                             msg=f"roundtrip failed at {index} -> {label}")
        for index in (17981, 17982, 17983, 35963, 35964, 107892, 107893, 108000):
            self.assertEqual(parse_timecode(df_label(index)).frame_index, index)

    def test_notation_and_locale_acceptance(self):
        self.assertEqual(parse_timecode("00：01：00：00").text, "00：01：00：00")
        self.assertEqual(jump_windows("00：01：00：00")[0][0], 1799)
        semi = parse_timecode("00:00:02;00")
        self.assertEqual((semi.seconds, semi.frames), (2, 0))
        three = parse_timecode("01:02:03")
        self.assertEqual((three.hours, three.minutes, three.seconds, three.frames),
                         (1, 2, 3, 0))

    def test_malformed_timecodes_raise(self):
        for bad in ("", "not-a-tc", "00:60:00:00", "00:00:60:00",
                    "00:00:00:30", "1:2:3:4:5"):
            with self.assertRaises(ValueError):
                parse_timecode(bad)
        # Three fields are valid HH:MM:SS (frame 0), not malformed.
        self.assertEqual(parse_timecode("00:01:00").frames, 0)


class SheetDecodingTests(unittest.TestCase):
    def test_shipped_example_loads_with_six_rows(self):
        sheet = load_handoff(SHEET)
        self.assertEqual(sheet.schema, SCHEMA)
        self.assertEqual(sheet.project, "Station light study")
        self.assertEqual([row.id for row in sheet.rows],
                         ["H01-mixed-canopy", "H02-panel-trap", "H03-crossing-20",
                          "H04-drop-jump", "H05-source-oob", "H06-addendum"])
        self.assertEqual(sheet.rows[5].kind, "supplement")

    def test_kind_aliases_including_chinese_addendum(self):
        self.assertEqual(normalize_kind("补行"), "supplement")
        self.assertEqual(normalize_kind("补充行"), "supplement")
        self.assertEqual(normalize_kind("附加行"), "supplement")
        self.assertEqual(normalize_kind("Addendum"), "supplement")
        self.assertEqual(normalize_kind(" 主行 "), "entry")
        self.assertEqual(normalize_kind(None), "entry")
        self.assertEqual(normalize_kind(""), "entry")
        with self.assertRaises(ValueError):
            normalize_kind("插曲")

    def test_json_schema_and_row_validation(self):
        with self.assertRaises(ValueError):
            decode_handoff({"schema": "wrong", "rows": []})
        with self.assertRaises(ValueError):
            decode_handoff({"schema": SCHEMA, "rows": []})
        with self.assertRaises(ValueError):
            decode_handoff({"schema": SCHEMA, "rows": [{"id": "a"}]})
        bad_dup = {"schema": SCHEMA, "rows": [
            {"id": "x", "program_tc": "00:00:00:02", "source_reel": "A",
             "source_tc": "00:00:00:02"},
            {"id": "x", "program_tc": "00:00:00:02", "source_reel": "A",
             "source_tc": "00:00:00:02"}]}
        with self.assertRaisesRegex(ValueError, "unique"):
            decode_handoff(bad_dup)

    def test_chinese_header_csv_with_bu_hang(self):
        csv_text = (
            "行号,类型,节目时间码,源卷,源时间码,备注\n"
            "C1,补行,00:00:00:02,A,00:00:00:02,正确的补行对\n"
        )
        sheet = handoff_from_csv(csv_text)
        self.assertEqual(sheet.rows[0].id, "C1")
        self.assertEqual(sheet.rows[0].kind, "supplement")
        self.assertEqual(sheet.rows[0].program_tc, "00:00:00:02")
        report = verify_handoff(load_project(STATION), sheet)
        self.assertEqual(report.results[0].status, MATCH)

    def test_english_header_csv_and_csv_safe_guard(self):
        csv_text = (
            "id,kind,program_tc,source_reel,source_tc\n"
            "E1,entry,00:00:00:02,A,00:00:00:01\n"
        )
        sheet = handoff_from_csv(csv_text)
        report = verify_handoff(load_project(STATION), sheet)
        self.assertEqual(report.results[0].status, MISMATCH)
        self.assertEqual(csv_safe("=1+1"), "'=1+1")
        self.assertEqual(csv_safe("@x"), "'@x")
        self.assertEqual(csv_safe("plain"), "plain")

    def test_project_title_and_hash_locks(self):
        project = load_project(STATION)
        wrong_title = decode_handoff({
            "schema": SCHEMA, "title": "other", "project": "Some other programme",
            "rows": [{"id": "1", "program_tc": "00:00:00:02", "source_reel": "A",
                      "source_tc": "00:00:00:02"}]})
        with self.assertRaisesRegex(ValueError, "belongs to"):
            verify_handoff(project, wrong_title)
        wrong_hash = decode_handoff({
            "schema": SCHEMA, "project": project.title, "project_sha256": "0" * 64,
            "rows": [{"id": "1", "program_tc": "00:00:00:02", "source_reel": "A",
                      "source_tc": "00:00:00:02"}]})
        with self.assertRaisesRegex(ValueError, "different revision"):
            verify_handoff(project, wrong_hash)


class ExampleSheetVerdictTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project, cls.sheet, cls.report = load_example_report()
        cls.by_id = {r.row.id: r for r in cls.report.results}

    def test_counts(self):
        self.assertEqual(self.report.counts, {
            "total": 6, MATCH: 3, MISMATCH: 1, OUT_OF_RANGE: 2, INVALID: 0,
            "supplement": 1, "verified": 3})
        self.assertFalse(self.report.all_verified)

    def test_h01_mixed_field_match_checks_both_fields(self):
        result = self.by_id["H01-mixed-canopy"]
        self.assertEqual(result.status, MATCH)
        self.assertTrue(result.reference_allowed)
        self.assertEqual(len(result.comparisons), 1)
        comparison = result.comparisons[0]
        self.assertTrue(comparison.matched)
        self.assertTrue(comparison.reel_matches and comparison.fields_match
                        and comparison.pixels_match)
        checks = {(check.parity): check for check in comparison.field_checks}
        self.assertEqual(set(checks), {"top", "bottom"})
        self.assertEqual((checks["top"].unit, checks["top"].frame,
                          checks["top"].occurrence, checks["top"].pixels_match,
                          checks["top"].fields_match), (4, 1, 3, True, True))
        self.assertEqual((checks["bottom"].unit, checks["bottom"].frame,
                          checks["bottom"].occurrence, checks["bottom"].pixels_match,
                          checks["bottom"].fields_match), (5, 2, 1, True, True))
        self.assertEqual(result.matched["program_frame"], 2)
        self.assertEqual(result.matched["source_unit"], 4)
        self.assertEqual(result.matched["program_reason"], "canonical")
        self.assertEqual(result.actual.native_units, (4, 5))
        self.assertEqual(result.actual.source_tc, "00:00:00:02")

    def test_h02_locatable_but_wrong_source_carries_field_nuance(self):
        result = self.by_id["H02-panel-trap"]
        self.assertEqual(result.status, MISMATCH)
        self.assertFalse(result.reference_allowed)
        self.assertIsNone(result.matched)
        comparison = result.comparisons[0]
        self.assertFalse(comparison.matched)
        checks = {check.parity: check for check in comparison.field_checks}
        # The claimed :01 window is ticks 2-3: top is the SAME film frame 1 as
        # the real top field, so the row bands match while the native address
        # (unit/take) does not.
        top = checks["top"]
        self.assertEqual((top.claimed_unit, top.claimed_frame), (2, 1))
        self.assertFalse(top.fields_match)
        self.assertTrue(top.pixels_match)
        # The real bottom field is film 2; the claim's bottom is film 1.
        bottom = checks["bottom"]
        self.assertEqual((bottom.claimed_unit, bottom.claimed_frame), (3, 1))
        self.assertFalse(bottom.fields_match)
        self.assertFalse(bottom.pixels_match)
        # The report names the cell the programme really used and its clock.
        self.assertEqual(result.actual.reel_id, "A")
        self.assertEqual(result.actual.native_units, (4, 5))
        self.assertEqual(result.actual.source_tc, "00:00:00:02")
        self.assertIn("00:00:00:02", result.message)
        self.assertIn("No programme reference", result.message)

    def test_h03_progressive_rate_mapping(self):
        result = self.by_id["H03-crossing-20"]
        self.assertEqual(result.status, MATCH)
        self.assertTrue(result.reference_allowed)
        check = result.comparisons[0].field_checks[0]
        self.assertEqual(check.parity, "progressive")
        self.assertEqual((check.unit, check.frame), (4, 4))
        self.assertTrue(check.fields_match and check.pixels_match)
        self.assertEqual(result.actual.reel_id, "B")
        self.assertEqual(result.actual.native_units, (4,))
        self.assertEqual(result.actual.source_tc, "00:00:00:05")

    def test_h04_drop_jump_keeps_both_flanking_windows(self):
        result = self.by_id["H04-drop-jump"]
        self.assertEqual(result.status, OUT_OF_RANGE)
        self.assertFalse(result.reference_allowed)
        self.assertEqual([w.reason for w in result.program_windows],
                         ["drop-before", "drop-after"])
        self.assertEqual([w.frame for w in result.program_windows], [1799, 1800])
        self.assertTrue(all(not w.in_bounds for w in result.program_windows))
        self.assertEqual(len(result.comparisons), 0)
        self.assertIn("1799, 1800", result.message)
        self.assertIn("kept and checked", result.message)

    def test_h05_source_oob_keeps_written_and_boundary_windows(self):
        result = self.by_id["H05-source-oob"]
        self.assertEqual(result.status, OUT_OF_RANGE)
        self.assertFalse(result.reference_allowed)
        self.assertEqual([w.reason for w in result.source_windows],
                         ["out-of-range", "boundary"])
        written, edge = result.source_windows
        self.assertEqual(written.unit, 300)
        self.assertFalse(written.in_bounds)
        self.assertFalse(written.resolvable)
        self.assertEqual(edge.unit, 104)
        self.assertTrue(edge.in_bounds and edge.resolvable)
        self.assertEqual([f.unit for f in edge.fields], [104, 104])
        self.assertTrue(edge.fields[1].synthetic)  # tail fill at reel end
        self.assertTrue(all(not c.matched for c in result.comparisons))
        self.assertIn("tick(s) 300", result.message)

    def test_h06_supplement_is_match_but_counted_separately(self):
        result = self.by_id["H06-addendum"]
        self.assertTrue(result.supplementary)
        self.assertEqual(result.row.kind, "supplement")
        self.assertEqual(result.status, MATCH)
        self.assertTrue(result.reference_allowed)
        # The human-readable report tags supplement rows with the Chinese label.
        self.assertIn("H06-addendum [补行]", report_text(self.report))

    def test_report_dict_is_json_serializable(self):
        encoded = self.report.encode()
        decoded = json.loads(encoded)
        self.assertEqual(decoded["schema"], REPORT_SCHEMA)
        self.assertEqual(decoded["counts"]["match"], 3)
        self.assertEqual(len(decoded["rows"]), 6)


class ReferenceIssuanceTests(unittest.TestCase):
    def test_matching_row_issues_readable_reference_with_handoff_evidence(self):
        project = load_project(STATION)
        report = verify_handoff(project, load_handoff(SHEET))
        result = next(r for r in report.results if r.row.id == "H01-mixed-canopy")
        with TemporaryDirectory() as tmp:
            package = Path(tmp) / "h01.zip"
            record, image = issue_pair_reference(package, project, result)
            self.assertTrue(package.exists())
            read_record, read_image = read_reference(package)
            self.assertEqual(read_record["schema"], "framecadence.reference/1")
            self.assertEqual(read_image, image)
            handoff = read_record["handoff"]
            self.assertEqual(handoff["schema"], SCHEMA)
            self.assertEqual(handoff["row_id"], "H01-mixed-canopy")
            self.assertEqual(handoff["program_tc"], "00:00:00:02")
            self.assertEqual(handoff["source_tc"], "00:00:00:02")
            self.assertEqual(handoff["resolved_program_window"], "canonical")
            self.assertEqual(handoff["resolved_source_unit"], 4)
            self.assertEqual(handoff["verdict"], MATCH)
            checked = {(c["parity"]): (c["fields_match"], c["pixels_match"])
                       for c in handoff["fields_checked"]}
            self.assertEqual(checked, {"top": (True, True), "bottom": (True, True)})
            self.assertEqual(record["handoff"]["row_id"], "H01-mixed-canopy")

    def test_issuance_refused_for_mismatch_and_out_of_range(self):
        project = load_project(STATION)
        report = verify_handoff(project, load_handoff(SHEET))
        for row_id in ("H02-panel-trap", "H04-drop-jump", "H05-source-oob"):
            result = next(r for r in report.results if r.row.id == row_id)
            with TemporaryDirectory() as tmp:
                with self.assertRaisesRegex(ValueError, "did not verify"):
                    issue_pair_reference(Path(tmp) / "x.zip", project, result)


class WindowSemanticsTests(unittest.TestCase):
    def test_skipped_program_code_rescued_by_either_flank_in_long_project(self):
        long_project = decode_handoff_project({
            "schema": "framecadence.project/1",
            "title": "Jump long",
            "fps": "30000/1001",
            "reels": [{"id": "R", "label": "Long progressive reel", "fps": "30000/1001",
                       "frames": 1900, "palette": "amber", "seed": 7, "cadence": []}],
            "shots": [{"id": "full", "reel_id": "R", "start": "0", "length": 1801,
                       "speed": "1"}],
        })
        # Written source clock lands on the AFTER flank label 00:01:00:02 (index 1800).
        after = check_pair(long_project, "00:01:00:00", "00:01:00:02", "R",
                           row_id="jump-after")
        self.assertEqual(after.status, MATCH, msg=after.message)
        self.assertTrue(after.reference_allowed)
        self.assertEqual([w.reason for w in after.program_windows],
                         ["drop-before", "drop-after"])
        self.assertEqual(after.matched["program_window"], 1)
        self.assertEqual(after.matched["program_reason"], "drop-after")
        self.assertEqual(after.matched["program_frame"], 1800)
        self.assertEqual(after.actual.source_tc, "00:01:00:02")

        # The same skipped programme code is rescued through the BEFORE flank.
        before = check_pair(long_project, "00:01:00:00", "00:00:59:29", "R",
                             row_id="jump-before")
        self.assertEqual(before.status, MATCH, msg=before.message)
        self.assertEqual(before.matched["program_window"], 0)
        self.assertEqual(before.matched["program_reason"], "drop-before")
        self.assertEqual(before.matched["program_frame"], 1799)
        self.assertEqual(before.actual.source_tc, "00:00:59:29")

    def test_oob_boundary_clamp_is_diagnostic_not_certification(self):
        gate = load_project(GATE)
        # Source :04 maps to native tick 9 on reel X (extent 9 -> OOB); the
        # retained boundary window is tick 8, whose synthetic tail field is
        # exactly the programme frame-0 cell.  It is checked and reported, but
        # the written code is out of range and must not gate a reference.
        result = check_pair(gate, "00:00:00:00", "00:00:00:04", "X",
                            row_id="gate-edge")
        self.assertEqual(result.status, OUT_OF_RANGE)
        self.assertFalse(result.reference_allowed)
        self.assertIsNone(result.matched)
        self.assertTrue(any(c.matched for c in result.comparisons))
        self.assertEqual(result.actual.native_units, (8, 8))
        with TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                issue_pair_reference(Path(tmp) / "g.zip", gate, result)
        # A plainly wrong in-range code is a mismatch, not an OOB.
        wrong = check_pair(gate, "00:00:00:00", "00:00:00:00", "X", row_id="gate-zero")
        self.assertEqual(wrong.status, MISMATCH)
        self.assertFalse(wrong.reference_allowed)

    def test_unknown_reel_is_invalid_but_program_cell_is_reported(self):
        project = load_project(STATION)
        result = check_pair(project, "00:00:00:02", "00:00:00:02", "ZZ",
                            row_id="bad-reel")
        self.assertEqual(result.status, INVALID)
        self.assertTrue(result.error)
        self.assertEqual(len(result.program_windows), 1)
        self.assertIsNotNone(result.actual)
        self.assertEqual(result.actual.reel_id, "A")

    def test_unreadable_code_is_invalid(self):
        project = load_project(STATION)
        result = check_pair(project, "gibberish", "00:00:00:02", "A", row_id="bad-tc")
        self.assertEqual(result.status, INVALID)
        self.assertIn("unreadable timecode", result.message)


class SupplementIsolationTests(unittest.TestCase):
    def test_addendum_never_rescues_a_wrong_main_row(self):
        project = load_project(STATION)
        sheet = decode_handoff({
            "schema": SCHEMA,
            "title": "rescue trap",
            "project": project.title,
            "rows": [
                {"id": "MAIN-wrong", "kind": "entry",
                 "program_tc": "00:00:00:02", "source_reel": "A",
                 "source_tc": "00:00:00:01"},
                {"id": "ADDENDUM-correct", "kind": "补行",
                 "program_tc": "00:00:00:02", "source_reel": "A",
                 "source_tc": "00:00:00:02",
                 "note": "补行 listing the correct source"},
            ],
        })
        report = verify_handoff(project, sheet)
        main, addendum = report.results
        self.assertEqual(main.row.id, "MAIN-wrong")
        self.assertEqual(main.status, MISMATCH)
        self.assertFalse(main.reference_allowed)
        self.assertEqual(addendum.status, MATCH)
        self.assertTrue(addendum.supplementary)
        self.assertTrue(addendum.reference_allowed)
        self.assertEqual(report.counts["supplement"], 1)
        with TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                issue_pair_reference(Path(tmp) / "main.zip", project, main)
            package = Path(tmp) / "add.zip"
            issue_pair_reference(package, project, addendum)
            record, _ = read_reference(package)
            self.assertEqual(record["handoff"]["row_id"], "ADDENDUM-correct")


class ReportAndCliTests(unittest.TestCase):
    def test_write_json_and_csv_reports(self):
        _project, _sheet, report = load_example_report()
        with TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "report.json"
            write_report(json_path, report)
            decoded = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(decoded["schema"], REPORT_SCHEMA)
            csv_path = Path(tmp) / "report.csv"
            write_report(csv_path, report)
            raw = csv_path.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))  # Excel BOM
            text = raw.decode("utf-8-sig")
            self.assertIn("H01-mixed-canopy", text)
            self.assertIn("H06-addendum", text)
            self.assertEqual(report_csv(report).count("\n"), 7)  # header + 6 rows

    def test_cli_strict_exit_codes_report_and_issue_dir(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = handoff_main([
                    str(SHEET), "-p", str(STATION),
                    "--report", str(tmp / "report.json")])
            self.assertEqual(code, 0)  # without --strict, findings do not fail
            self.assertTrue((tmp / "report.json").exists())

            with redirect_stdout(io.StringIO()):
                strict_code = handoff_main([
                    str(SHEET), "-p", str(STATION), "--strict"])
            self.assertEqual(strict_code, 1)  # sheet has mismatch/range rows

            good = tmp / "good.json"
            good.write_text(json.dumps({
                "schema": SCHEMA,
                "title": "one good row",
                "project": "Station light study",
                "rows": [{"id": "GOOD1", "kind": "entry",
                          "program_tc": "00:00:00:02", "source_reel": "A",
                          "source_tc": "00:00:00:02"}],
            }, ensure_ascii=False), encoding="utf-8")
            issue_dir = tmp / "refs"
            with redirect_stdout(io.StringIO()):
                good_code = handoff_main([
                    str(good), "-p", str(STATION), "--strict",
                    "--report", str(tmp / "good.csv"),
                    "--issue-dir", str(issue_dir)])
            self.assertEqual(good_code, 0)
            packages = sorted(issue_dir.glob("*.zip"))
            self.assertEqual([p.name for p in packages], ["GOOD1-reference.zip"])
            record, _ = read_reference(packages[0])
            self.assertEqual(record["handoff"]["row_id"], "GOOD1")
            csv_bytes = (tmp / "good.csv").read_bytes()
            self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))

            with redirect_stdout(io.StringIO()):
                missing_code = handoff_main([
                    str(tmp / "nope.json"), "-p", str(STATION)])
            self.assertEqual(missing_code, 2)


def decode_handoff_project(document):
    """Decode a project dict without needing a file."""
    from framecadence.exchange import decode_project
    return decode_project(json.dumps(document))


if __name__ == "__main__":
    unittest.main()
