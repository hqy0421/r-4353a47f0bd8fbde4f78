"""Cut-handoff pair checking against the existing frame-by-frame conform.

A cutting handoff sheet writes, for every grid row, a pair of 29.97
drop-frame clocks: the programme cell and the source-reel cell.  Both codes
being locatable does not prove the programme actually used that source cell:
a programme frame can mix native fields from two film frames, and a source
clock can land on a neighbouring field window.

This module reads the pair through :mod:`framecadence.conform.timecode`,
resolves each code into candidate address *windows* (a drop jump or an
out-of-range code keeps both windows instead of guessing), and checks the
claimed source window against the native fields the programme sample really
uses.  Mixed-field programme cells have every used field checked.  Supplementary
rows (``补行``) are isolated rows: they are never treated as an additional
source for another row.

A programme reference may be issued for a row only when a retained window pair
matches the conform at both the native-field address and the scan-raster
level.  Failed rows report the cell the programme actually used.
"""

from dataclasses import asdict, dataclass, replace
from fractions import Fraction
import argparse
import csv
import io
import json
import math
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile

from .conform.mapping import Field, Sample, Timeline
from .conform.timecode import TC_RATE, Timecode, df_label, parse_timecode
from .exchange import _replace_bytes, encode_project, json_bytes, make_reference
from .media.pixels import HEIGHT, WIDTH, render

SCHEMA = "framecadence.handoff/1"
REPORT_SCHEMA = "framecadence.handoff-report/1"
REFERENCE_HANDOFF_KEY = "handoff"

MAX_ROWS = 500
MAX_SHEET_BYTES = 1024 * 1024

MATCH = "match"
MISMATCH = "mismatch"
OUT_OF_RANGE = "out_of_range"
INVALID = "invalid"

ENTRY = "entry"
SUPPLEMENT = "supplement"

#: Window reasons that are direct interpretations of the written code itself
#: (its canonical label, or one of the two real flanks of a dropped label).
#: A match reached only through the range-edge clamp is diagnostic and may not
#: certify the written pair.
CODE_WINDOW_REASONS = frozenset({"canonical", "drop-before", "drop-after"})

KIND_ALIASES = {
    "entry": ENTRY, "main": ENTRY, "normal": ENTRY, "primary": ENTRY,
    "row": ENTRY, "正行": ENTRY, "主行": ENTRY, "普通行": ENTRY, "常规": ENTRY,
    "supplement": SUPPLEMENT, "supplementary": SUPPLEMENT, "addendum": SUPPLEMENT,
    "extra": SUPPLEMENT, "added": SUPPLEMENT, "补行": SUPPLEMENT, "补": SUPPLEMENT,
    "附加行": SUPPLEMENT, "补充行": SUPPLEMENT, "附加": SUPPLEMENT, "补充": SUPPLEMENT,
}

_HEADER_ALIASES = {
    "id": "id", "row": "id", "row id": "id", "rowid": "id", "编号": "id", "行号": "id", "序号": "id",
    "kind": "kind", "type": "kind", "role": "kind", "row type": "kind",
    "类型": "kind", "行类型": "kind", "种类": "kind",
    "program_tc": "program_tc", "program tc": "program_tc", "program_timecode": "program_tc",
    "program timecode": "program_tc", "programme_tc": "program_tc", "programme timecode": "program_tc",
    "program": "program_tc", "programme": "program_tc", "节目时间码": "program_tc",
    "节目tc": "program_tc", "节目 t c": "program_tc", "节目码": "program_tc", "节目": "program_tc",
    "source_reel": "source_reel", "source reel": "source_reel", "reel": "source_reel",
    "reel_id": "source_reel", "reel id": "source_reel", "卷": "source_reel",
    "源卷": "source_reel", "源卷id": "source_reel", "源卷号": "source_reel", "母卷": "source_reel",
    "source_tc": "source_tc", "source tc": "source_tc", "source_timecode": "source_tc",
    "source timecode": "source_tc", "source": "source_tc",
    "源时间码": "source_tc", "源tc": "source_tc", "源码": "source_tc", "源": "source_tc",
    "note": "note", "memo": "note", "notes": "note", "remark": "note",
    "备注": "note", "说明": "note", "注释": "note",
}


def normalize_kind(value):
    if value is None:
        return ENTRY
    key = str(value).strip().lower()
    if key == "":
        return ENTRY
    if key in KIND_ALIASES:
        return KIND_ALIASES[key]
    if str(value).strip() in KIND_ALIASES:
        return KIND_ALIASES[str(value).strip()]
    raise ValueError(f"Unknown row kind {value!r}; use entry or supplement (补行).")


def _pick(mapping, *keys, default=""):
    for key in keys:
        if key in mapping and mapping[key] is not None and str(mapping[key]).strip() != "":
            return str(mapping[key]).strip()
    return default


@dataclass(frozen=True)
class HandoffRow:
    id: str
    program_tc: str
    source_reel: str
    source_tc: str
    kind: str = ENTRY
    note: str = ""


@dataclass(frozen=True)
class HandoffSheet:
    title: str
    rows: tuple[HandoffRow, ...]
    project: str = ""
    project_sha256: str = ""
    timebase: str = "29.97-drop"
    schema: str = SCHEMA
    source_path: str = ""


def row_from_dict(item, index, default_reel=""):
    if not isinstance(item, dict):
        raise ValueError(f"Handoff row {index + 1} is not an object.")
    normalized = {}
    for key, value in item.items():
        if key is None:
            continue
        alias = _HEADER_ALIASES.get(str(key).strip().lower(),
                                   _HEADER_ALIASES.get(str(key).strip()))
        if alias:
            normalized.setdefault(alias, value)
    row_id = _pick(normalized, "id", default=f"R{index + 1:03d}")
    program_tc = _pick(normalized, "program_tc")
    source_tc = _pick(normalized, "source_tc")
    source_reel = _pick(normalized, "source_reel", default=default_reel)
    kind = normalize_kind(normalized.get("kind")) if normalized.get("kind") is not None else ENTRY
    note = _pick(normalized, "note")
    if not program_tc:
        raise ValueError(f"Handoff row {row_id} is missing the programme timecode.")
    if not source_tc:
        raise ValueError(f"Handoff row {row_id} is missing the source-reel timecode.")
    if not source_reel:
        raise ValueError(f"Handoff row {row_id} is missing the source reel id.")
    return HandoffRow(row_id, program_tc, source_reel, source_tc, kind, note)


def decode_handoff(data, source_path=""):
    """Decode a JSON handoff sheet (``framecadence.handoff/1``).

    Accepts JSON text, bytes (UTF-8, optional BOM) or an already-decoded dict.
    """
    if isinstance(data, dict):
        document = data
    else:
        if isinstance(data, (bytes, bytearray)):
            data = bytes(data).decode("utf-8-sig")
        try:
            document = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValueError("The handoff sheet is not valid JSON.") from error
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        raise ValueError(f"The file is not a FrameCadence handoff sheet ({SCHEMA}).")
    raw_rows = document.get("rows")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError("The handoff sheet needs at least one row.")
    if len(raw_rows) > MAX_ROWS:
        raise ValueError(f"Keep handoff sheets within {MAX_ROWS} rows.")
    default_reel = str(document.get("source_reel", "") or "").strip()
    rows = tuple(row_from_dict(item, index, default_reel)
                 for index, item in enumerate(raw_rows))
    ids = [row.id for row in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("Handoff row ids must be unique.")
    return HandoffSheet(
        title=str(document.get("title", "Handoff sheet") or "Handoff sheet"),
        rows=rows,
        project=str(document.get("project", "") or ""),
        project_sha256=str(document.get("project_sha256", "") or ""),
        timebase=str(document.get("timebase", "29.97-drop") or "29.97-drop"),
        source_path=str(source_path),
    )


def handoff_from_csv(text, source_path=""):
    """Decode a CSV handoff sheet, accepting English and Chinese headers."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ValueError("The CSV handoff sheet has no header row.")
    rows = []
    for index, raw in enumerate(reader):
        if raw is None or all(value is None or str(value).strip() == "" for value in raw.values()):
            continue
        rows.append(row_from_dict(raw, index))
    if not rows:
        raise ValueError("The CSV handoff sheet contains no rows.")
    ids = [row.id for row in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("Handoff row ids must be unique.")
    return HandoffSheet("CSV handoff sheet", tuple(rows), source_path=str(source_path))


def load_handoff(path):
    path = Path(path)
    raw = path.read_bytes()
    if len(raw) > MAX_SHEET_BYTES:
        raise ValueError("The handoff sheet is too large.")
    if path.suffix.lower() == ".csv":
        return handoff_from_csv(raw, path)
    stripped = raw.lstrip()
    if stripped.startswith(b"{"):
        return decode_handoff(raw, path)
    return handoff_from_csv(raw, path)


@dataclass(frozen=True)
class ProgramWindow:
    tc_text: str
    tc_index: int
    frame: int
    reason: str
    in_bounds: bool


@dataclass(frozen=True)
class SourceWindow:
    tc_text: str
    tc_index: int
    reel_id: str
    cursor: Fraction
    unit: int
    reason: str
    in_bounds: bool
    resolvable: bool
    frame: int | None
    fields: tuple[Field, ...]


@dataclass(frozen=True)
class FieldCheck:
    parity: str
    rows: str
    unit: int
    frame: int
    occurrence: int
    synthetic: bool
    claimed_present: bool
    claimed_unit: int | None
    claimed_frame: int | None
    claimed_parity: str | None
    fields_match: bool
    pixels_match: bool


@dataclass(frozen=True)
class Comparison:
    program_index: int
    source_index: int
    reel_matches: bool
    fields_match: bool
    pixels_match: bool
    matched: bool
    field_checks: tuple[FieldCheck, ...]
    note: str


@dataclass(frozen=True)
class ActualCell:
    program_frame: int
    shot_id: str
    reel_id: str
    cursor: str
    native_units: tuple[int, ...]
    source_tc: str
    source_tc_nearby: tuple[str, ...]
    fields: tuple[dict, ...]
    raster_sha256: str
    nearest: bool = False

    def brief(self):
        if self.fields:
            parts = []
            for field in self.fields:
                tail = " · tail fill" if field.get("synthetic") else ""
                parts.append(
                    f"{field['parity']} rows from film {field['frame']} "
                    f"(native tick {field['unit']}, take {field['occurrence']}{tail})")
            return f"reel {self.reel_id} ticks {list(self.native_units)}: " + " / ".join(parts)
        return f"reel {self.reel_id} progressive film frame {self.native_units[0]}"


@dataclass(frozen=True)
class RowResult:
    row: HandoffRow
    status: str
    reference_allowed: bool
    program_windows: tuple[ProgramWindow, ...]
    source_windows: tuple[SourceWindow, ...]
    comparisons: tuple[Comparison, ...]
    actual: ActualCell | None
    matched: dict | None
    message: str
    error: str = ""

    @property
    def supplementary(self):
        return self.row.kind == SUPPLEMENT

    @property
    def verified(self):
        return self.status == MATCH

    def to_dict(self):
        return {
            "id": self.row.id,
            "kind": self.row.kind,
            "supplementary": self.supplementary,
            "note": self.row.note,
            "program_tc": self.row.program_tc,
            "source_reel": self.row.source_reel,
            "source_tc": self.row.source_tc,
            "status": self.status,
            "reference_allowed": self.reference_allowed,
            "error": self.error,
            "message": self.message,
            "program_windows": [asdict(window) for window in self.program_windows],
            "source_windows": [
                {
                    "tc_text": window.tc_text,
                    "tc_index": window.tc_index,
                    "reel_id": window.reel_id,
                    "cursor": str(window.cursor),
                    "unit": window.unit,
                    "reason": window.reason,
                    "in_bounds": window.in_bounds,
                    "resolvable": window.resolvable,
                    "frame": window.frame,
                    "fields": [asdict(field) for field in window.fields],
                }
                for window in self.source_windows
            ],
            "comparisons": [
                {
                    "program_window": comparison.program_index,
                    "source_window": comparison.source_index,
                    "reel_matches": comparison.reel_matches,
                    "fields_match": comparison.fields_match,
                    "pixels_match": comparison.pixels_match,
                    "matched": comparison.matched,
                    "note": comparison.note,
                    "field_checks": [asdict(check) for check in comparison.field_checks],
                }
                for comparison in self.comparisons
            ],
            "actual": asdict(self.actual) if self.actual is not None else None,
            "matched": self.matched,
        }


@dataclass(frozen=True)
class HandoffReport:
    sheet: HandoffSheet
    project_title: str
    project_sha256: str
    results: tuple[RowResult, ...]

    @property
    def counts(self):
        counts = {MATCH: 0, MISMATCH: 0, OUT_OF_RANGE: 0, INVALID: 0}
        supplements = 0
        for result in self.results:
            counts[result.status] = counts.get(result.status, 0) + 1
            supplements += result.supplementary
        counts["total"] = len(self.results)
        counts["supplement"] = supplements
        counts["verified"] = counts[MATCH]
        return counts

    @property
    def all_verified(self):
        return bool(self.results) and all(result.status == MATCH for result in self.results)

    def to_dict(self):
        return {
            "schema": REPORT_SCHEMA,
            "sheet": self.sheet.title,
            "sheet_source": self.sheet.source_path,
            "project": self.project_title,
            "project_sha256": self.project_sha256,
            "counts": self.counts,
            "rows": [result.to_dict() for result in self.results],
        }

    def encode(self):
        return json_bytes(self.to_dict())


def _program_windows(tc, project):
    windows = []
    for index, reason in parse_timecode_candidates(tc):
        frame = int(Fraction(index) * project.fps / TC_RATE)
        windows.append(ProgramWindow(tc.text, index, frame, reason,
                                     0 <= frame < project.length))
    # An unambiguous code that lands outside the programme keeps the written
    # window and adds the nearest in-range cell as the second retained window.
    if len(windows) == 1 and not windows[0].in_bounds:
        written = replace(windows[0], reason="out-of-range")
        edge = ProgramWindow(tc.text, windows[0].tc_index, project.length - 1,
                             "boundary", True)
        windows = (written, edge)
    return tuple(windows)


def parse_timecode_candidates(tc):
    """Thin wrapper so callers can pass a string or a parsed Timecode."""
    from .conform.timecode import candidate_indices
    return candidate_indices(tc)


def _source_windows(tc, reel):
    windows = []
    for index, reason in parse_timecode_candidates(tc):
        cursor = Fraction(index) * reel.unit_rate / TC_RATE
        unit = int(cursor)
        if reel.cadence:
            extent = reel.units
            in_bounds = 0 <= unit < extent
            if in_bounds:
                first_field = _field_at(reel, unit)
                if unit + 1 < reel.units:
                    second_field = _field_at(reel, unit + 1)
                else:
                    opposite = "bottom" if first_field.parity == "top" else "top"
                    second_field = Field(first_field.frame, first_field.unit,
                                         first_field.occurrence, opposite, synthetic=True)
                fields = (first_field, second_field)
                frame = None
                resolvable = True
            else:
                fields, frame, resolvable = (), None, False
        else:
            extent = reel.frames
            in_bounds = 0 <= unit < extent
            if in_bounds:
                fields, frame, resolvable = (), unit, True
            else:
                fields, frame, resolvable = (), None, False
        windows.append(SourceWindow(tc.text, index, reel.id, cursor, unit, reason,
                                    in_bounds, resolvable, frame, fields))
    if len(windows) == 1 and not windows[0].in_bounds:
        written = replace(windows[0], reason="out-of-range")
        edge_unit = (reel.units if reel.cadence else reel.frames) - 1
        edge_cursor = Fraction(edge_unit)
        if reel.cadence:
            first_field = _field_at(reel, edge_unit)
            if edge_unit + 1 < reel.units:
                second_field = _field_at(reel, edge_unit + 1)
            else:
                opposite = "bottom" if first_field.parity == "top" else "top"
                second_field = Field(first_field.frame, first_field.unit,
                                     first_field.occurrence, opposite, synthetic=True)
            edge_fields = (first_field, second_field)
            edge_frame = None
        else:
            edge_fields, edge_frame = (), edge_unit
        edge = SourceWindow(tc.text, windows[0].tc_index, reel.id, edge_cursor, edge_unit,
                             "boundary", True, True, edge_frame, edge_fields)
        windows = (written, edge)
    return tuple(windows)


def _field_at(reel, unit):
    from .conform.mapping import field_at
    return field_at(reel, unit)


def _claim_sample(window):
    frame = window.frame
    if frame is None and window.fields:
        frame = window.fields[0].frame
    return Sample(0, Fraction(0), "", 0, window.reel_id, window.cursor,
                   frame if frame is not None else 0, window.fields)


def _parity_rows(rgb, parity):
    stride = WIDTH * 3
    if parity == "progressive":
        return rgb
    want_even = parity == "top"  # render() assigns even raster rows to "top"
    return b"".join(rgb[y * stride:(y + 1) * stride]
                    for y in range(HEIGHT) if (y % 2 == 0) == want_even)


def _field_checks(sample, claim, program_rgb, claim_rgb):
    checks = []
    if not sample.fields:
        claimed_frame = claim.frame
        match = claimed_frame == sample.frame
        band = _parity_rows(program_rgb, "progressive") == _parity_rows(claim_rgb, "progressive")
        checks.append(FieldCheck(
            "progressive", "all raster rows", sample.frame, sample.frame, 1, False,
            claimed_frame is not None, claimed_frame, claimed_frame, None, match, band))
        return tuple(checks)
    claim_by_parity = {field.parity: field for field in claim.fields}
    for actual in sample.fields:
        claimed = claim_by_parity.get(actual.parity)
        if claimed is None:
            checks.append(FieldCheck(
                actual.parity,
                "even rows" if actual.parity == "top" else "odd rows",
                actual.unit, actual.frame, actual.occurrence, actual.synthetic,
                False, None, None, None, False, False))
            continue
        identity = (claimed.unit == actual.unit and claimed.frame == actual.frame
                    and claimed.parity == actual.parity)
        band_equal = (_parity_rows(program_rgb, actual.parity)
                      == _parity_rows(claim_rgb, actual.parity))
        checks.append(FieldCheck(
            actual.parity,
            "even rows" if actual.parity == "top" else "odd rows",
            actual.unit, actual.frame, actual.occurrence, actual.synthetic,
            True, claimed.unit, claimed.frame, claimed.parity, identity, band_equal))
    return tuple(checks)


def _compare(project, timeline, program_window, source_window):
    sample = timeline.sample(program_window.frame)
    if not source_window.resolvable:
        return Comparison(
            0, 0, sample.reel_id == source_window.reel_id, False, False, False, (),
            f"Source window at native tick {source_window.unit} is outside reel "
            f"{source_window.reel_id}; its fields cannot be resolved.")
    claim = _claim_sample(source_window)
    program_rgb = render(project, sample)
    claim_rgb = render(project, claim)
    checks = _field_checks(sample, claim, program_rgb, claim_rgb)
    reel_matches = sample.reel_id == source_window.reel_id
    if sample.fields:
        fields_match = (reel_matches and len(sample.fields) == len(source_window.fields)
                        and all(check.fields_match for check in checks))
    else:
        fields_match = reel_matches and bool(checks) and checks[0].fields_match
    pixels_match = program_rgb == claim_rgb
    matched = reel_matches and fields_match and pixels_match
    notes = []
    if not reel_matches:
        notes.append(f"program uses reel {sample.reel_id}, not {source_window.reel_id}")
    if reel_matches and not fields_match:
        notes.append("native field window differs")
    if fields_match and not pixels_match:
        notes.append("scan rows differ")
    note = "; ".join(notes) or "native fields and scan rows agree"
    return Comparison(0, 0, reel_matches, fields_match, pixels_match, matched,
                      checks, note)


def _inverse_source_tc(sample, reel):
    """Label(s) of 29.97 clocks whose floor-mapped window starts at this tick."""
    if sample.fields:
        start_unit = sample.fields[0].unit
    else:
        start_unit = sample.frame
    lower = Fraction(start_unit) * TC_RATE / reel.unit_rate
    upper = Fraction(start_unit + 1) * TC_RATE / reel.unit_rate
    exact = None
    for index in range(math.floor(lower), math.ceil(upper) + 1):
        if lower <= index < upper:
            exact = index
            break
    nearby = []
    for index in (math.floor(lower), math.ceil(upper)):
        label = df_label(index) if index >= 0 else ""
        if label and index != exact and label not in nearby:
            nearby.append(label)
    return (df_label(exact) if exact is not None else ""), tuple(nearby[:2])


def _actual_cell(sample, project, nearest=False):
    reel = project.reel(sample.reel_id)
    source_tc, nearby = _inverse_source_tc(sample, reel)
    if sample.fields:
        units = tuple(field.unit for field in sample.fields)
        fields = tuple(asdict(field) for field in sample.fields)
    else:
        units = (sample.frame,)
        fields = ()
    from hashlib import sha256
    digest = sha256(render(project, sample)).hexdigest()
    return ActualCell(sample.output, sample.shot_id, sample.reel_id, str(sample.cursor),
                      units, source_tc, nearby, fields, digest, nearest)


def _window_brief_source(window):
    if not window.resolvable:
        return f"reel {window.reel_id} native tick {window.unit} (unresolved/out of range)"
    if window.fields:
        return "reel {reel} ticks {units}: {detail}".format(
            reel=window.reel_id,
            units=[field.unit for field in window.fields],
            detail=" / ".join(
                f"{field.parity} film {field.frame}"
                + (" tail-fill" if field.synthetic else f" take {field.occurrence}")
                for field in window.fields))
    return f"reel {window.reel_id} progressive frame {window.frame}"


def _build_message(result, row, project, timeline, first_match=None):
    status = result.status
    if status == INVALID:
        return f"Row {row.id} cannot be read: {result.error}"
    actual = result.actual
    if status == MATCH:
        matched = result.matched
        pw = result.program_windows[matched["program_window"]]
        sw = result.source_windows[matched["source_window"]]
        sample = timeline.sample(matched["program_frame"])
        via = ""
        if pw.reason not in ("canonical",) or sw.reason not in ("canonical",):
            via = (f" The retained {pw.reason}/{sw.reason} window "
                   f"({pw.tc_text} -> frame {pw.frame}; {sw.tc_text} -> tick {sw.unit}) "
                   "is the one that agrees.")
        return (f"Verified row {row.id}: programme frame {sample.output} ({sample.shot_id}) "
                f"truly uses {actual.brief()}. The pair {row.program_tc} / "
                f"{row.source_reel} {row.source_tc} resolves to the same native fields and "
                f"scan rows.{via} A programme reference may be issued for this pair.")
    if status == OUT_OF_RANGE:
        problems = []
        bad_program = [window for window in result.program_windows if not window.in_bounds]
        if bad_program:
            frames = ", ".join(str(window.frame) for window in bad_program)
            problems.append(f"programme clock {row.program_tc} resolves to frame(s) {frames} "
                           f"outside the {project.length}-frame programme")
        bad_source = [window for window in result.source_windows if not window.in_bounds]
        if bad_source:
            ticks = ", ".join(str(window.unit) for window in bad_source)
            problems.append(f"source clock {row.source_tc} on reel {row.source_reel} resolves "
                            f"to native tick(s) {ticks} outside the reel extent")
        anomaly_reasons = {
            window.reason for window in (*result.program_windows, *result.source_windows)
            if window.reason in ("drop-before", "drop-after", "boundary", "out-of-range")
        }
        kept = (" Every retained candidate window (drop-jump flanks or range edge) was kept "
                "and checked instead of picking one.") if anomaly_reasons else ""
        edge_agrees = ""
        if first_match is not None and result.matched is None:
            _pi, _si, pw, sw = first_match
            edge_agrees = (
                f" The retained nearest-edge window ({pw.reason} programme frame {pw.frame}; "
                f"{sw.reason} source tick {sw.unit}) does reproduce the actual cell, but the "
                "written code itself is out of range, so this pair cannot be certified or "
                "issue a reference until the sheet is corrected.")
        nearest = ""
        if actual is not None and actual.nearest:
            nearest = (f" Nearest in-range programme cell is frame {actual.program_frame} "
                       f"({actual.shot_id}); it actually uses {actual.brief()}.")
        return (f"Row {row.id} is out of range and cannot be certified from this pair: "
                + "; ".join(problems) + "." + kept + edge_agrees + nearest)
    # MISMATCH
    written = _window_brief_source(result.source_windows[0])
    reasons = []
    for comparison in result.comparisons:
        if not comparison.matched and comparison.note:
            reasons.append(comparison.note)
    reason_text = (" Checked " + "; ".join(dict.fromkeys(reasons)) + ".") if reasons else ""
    actual_text = ""
    if actual is not None:
        clock = f"source clock {actual.source_tc}" if actual.source_tc else (
            "nearest source clocks " + "/".join(actual.source_tc_nearby)
            if actual.source_tc_nearby else "an unaligned fractional native address")
        actual_text = (f" Programme frame {actual.program_frame} ({actual.shot_id}) actually "
                       f"uses {actual.brief()}; the matching source window is {clock}.")
    return (f"Row {row.id} pair does not match the conform: written source {row.source_reel} "
            f"{row.source_tc} resolves to {written}.{reason_text}{actual_text} "
            f"No programme reference is issued for this pair.")


def verify_row(project, row, timeline=None):
    """Check one handoff pair against the project's frame-by-frame conform."""
    timeline = timeline or Timeline(project)
    try:
        program_tc = parse_timecode(row.program_tc)
        source_tc = parse_timecode(row.source_tc)
    except ValueError as error:
        return RowResult(row, INVALID, False, (), (), (), None, None,
                         f"Row {row.id} has an unreadable timecode pair.", str(error))
    try:
        reel = project.reel(row.source_reel)
    except ValueError as error:
        program_windows = _program_windows(program_tc, project)
        actual = None
        primary = next((window for window in program_windows if window.in_bounds), None)
        if primary is not None:
            actual = _actual_cell(timeline.sample(primary.frame), project)
        message = (f"Row {row.id} names unknown source reel {row.source_reel}. "
                   + (f"The programme cell is on reel {actual.reel_id}." if actual else
                      "No programme window could be resolved either."))
        return RowResult(row, INVALID, False, program_windows, (), (), actual, None,
                         message, str(error))

    program_windows = _program_windows(program_tc, project)
    source_windows = _source_windows(source_tc, reel)

    comparisons = []
    first_match = None
    for pi, pw in enumerate(program_windows):
        if not pw.in_bounds:
            continue
        for si, sw in enumerate(source_windows):
            comparison = _compare(project, timeline, pw, sw)
            comparison = replace(comparison, program_index=pi, source_index=si)
            comparisons.append(comparison)
            if comparison.matched and first_match is None:
                first_match = (pi, si, pw, sw)

    any_oob = any(not window.in_bounds for window in program_windows) or any(
        not window.in_bounds for window in source_windows)

    # A window the written code itself denotes (its canonical address or one of
    # the two drop-jump flanks) may certify the pair.  A match found only through
    # the range-edge clamp is evidence for the "actual cell" report but the
    # written code is still out of range and cannot issue a reference.
    def code_owned(pi, si):
        return (program_windows[pi].reason in CODE_WINDOW_REASONS
                and source_windows[si].reason in CODE_WINDOW_REASONS)

    matched = None
    if first_match is not None and code_owned(first_match[0], first_match[1]):
        pi, si, pw, sw = first_match
        matched = {
            "program_window": pi,
            "source_window": si,
            "program_frame": pw.frame,
            "program_tc_index": pw.tc_index,
            "program_reason": pw.reason,
            "source_reel": sw.reel_id,
            "source_tc_index": sw.tc_index,
            "source_unit": sw.unit,
            "source_reason": sw.reason,
        }
        status, allowed = MATCH, True
    elif any_oob:
        status, allowed = OUT_OF_RANGE, False
    else:
        status, allowed = MISMATCH, False

    if matched is not None:
        # The reported actual cell is the one belonging to the window pair that
        # genuinely matched (which may be the second window retained at a jump).
        actual = _actual_cell(timeline.sample(matched["program_frame"]), project)
    else:
        # The "actual cell" is the programme cell named by the first retained
        # programme window; an OOB primary points at the boundary twin instead.
        primary = program_windows[0]
        if not primary.in_bounds:
            edge_index = next((i for i, window in enumerate(program_windows)
                               if window.in_bounds and window.reason == "boundary"), None)
            if edge_index is not None:
                primary = program_windows[edge_index]
        actual = (_actual_cell(timeline.sample(primary.frame), project,
                               nearest=primary.reason == "boundary")
                  if primary.in_bounds else None)

    result = RowResult(row, status, allowed, program_windows, source_windows,
                       tuple(comparisons), actual, matched, "")
    message = _build_message(result, row, project, timeline, first_match)
    return replace(result, message=message)


def verify_handoff(project, sheet):
    """Verify every row of a handoff sheet; rows are checked independently."""
    if sheet.project and sheet.project != project.title:
        raise ValueError(
            f"Handoff sheet {sheet.title!r} belongs to {sheet.project!r}, "
            f"not the open programme {project.title!r}.")
    digest = sha256_hex(encode_project(project))
    if sheet.project_sha256 and sheet.project_sha256 != digest:
        raise ValueError("The handoff sheet was written for a different revision of the project.")
    timeline = Timeline(project)
    results = tuple(verify_row(project, row, timeline) for row in sheet.rows)
    return HandoffReport(sheet, project.title, digest, results)


# Friendly aliases for callers that prefer the verb form.
check_handoff = verify_handoff


def check_pair(project, program_tc, source_tc, source_reel, row_id="pair", note="",
               kind=ENTRY, timeline=None):
    """Check a single inline pair without building a sheet file."""
    row = HandoffRow(row_id, program_tc, source_reel, source_tc, kind, note)
    return verify_row(project, row, timeline)


verify_pair = check_pair


def sha256_hex(data):
    from hashlib import sha256
    return sha256(data).hexdigest()


def issue_pair_reference(path, project, result):
    """Export the frame reference for a verified pair, carrying the pair evidence.

    Raises ``ValueError`` unless the row matched through its retained windows.
    The package keeps the standard ``reference.json`` + ``reference.ppm``
    contract so the existing reference inspector can read it; the handoff pair
    is recorded under the ``handoff`` key.
    """
    if result.status != MATCH or not result.reference_allowed or result.matched is None:
        raise ValueError(f"Row {result.row.id} did not verify; no reference may be issued for this pair.")
    frame = result.matched["program_frame"]
    sample = Timeline(project).sample(frame)
    record, image = make_reference(project, sample)
    matched_comparison = next(
        comparison for comparison in result.comparisons
        if comparison.program_index == result.matched["program_window"]
        and comparison.source_index == result.matched["source_window"])
    record[REFERENCE_HANDOFF_KEY] = {
        "schema": SCHEMA,
        "row_id": result.row.id,
        "kind": result.row.kind,
        "program_tc": result.row.program_tc,
        "source_reel": result.row.source_reel,
        "source_tc": result.row.source_tc,
        "resolved_program_frame": frame,
        "resolved_program_window": result.matched["program_reason"],
        "resolved_source_unit": result.matched["source_unit"],
        "resolved_source_window": result.matched["source_reason"],
        "fields_checked": [asdict(check) for check in matched_comparison.field_checks],
        "verdict": result.status,
        "message": result.message,
    }
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("reference.ppm", image)
        archive.writestr("reference.json", json_bytes(record))
    _replace_bytes(path, buffer.getvalue())
    return record, image


export_pair_reference = issue_pair_reference


def csv_safe(value):
    text = "" if value is None else str(value)
    if text.lstrip().startswith(("=", "@", "+", "-")):
        return "'" + text
    return text


def report_csv(report):
    target = io.StringIO(newline="")
    writer = csv.writer(target)
    writer.writerow([
        "row_id", "kind", "supplement", "program_tc", "source_reel", "source_tc",
        "status", "reference_allowed", "matched_program_frame", "actual_shot",
        "actual_reel", "actual_cell", "message",
    ])
    for result in report.results:
        actual = result.actual
        writer.writerow([
            csv_safe(result.row.id), csv_safe(result.row.kind), result.supplementary,
            csv_safe(result.row.program_tc), csv_safe(result.row.source_reel),
            csv_safe(result.row.source_tc), result.status, result.reference_allowed,
            result.matched["program_frame"] if result.matched else "",
            actual.shot_id if actual else "", actual.reel_id if actual else "",
            csv_safe(actual.brief() if actual else ""), csv_safe(result.message),
        ])
    return target.getvalue()


def write_report(path, report):
    path = Path(path)
    if path.suffix.lower() == ".csv":
        _replace_bytes(path, ("\ufeff" + report_csv(report)).encode("utf-8"))
    else:
        _replace_bytes(path, report.encode())
    return path


def report_text(report):
    lines = [f"Handoff check · {report.sheet.title} → {report.project_title}"]
    counts = report.counts
    lines.append(
        f"Rows {counts['total']}: {counts[MATCH]} verified, {counts[MISMATCH]} mismatch, "
        f"{counts[OUT_OF_RANGE]} out of range, {counts[INVALID]} unreadable; "
        f"{counts['supplement']} supplement row(s) kept separate.")
    for result in report.results:
        tag = {MATCH: "MATCH ", MISMATCH: "DIFF  ", OUT_OF_RANGE: "RANGE ", INVALID: "ERROR "}[
            result.status]
        kind = " [补行]" if result.supplementary else ""
        lines.append(f"  {tag} {result.row.id}{kind}  {result.message}")
    return "\n".join(lines)


def _safe_filename(value):
    return "".join(char if char.isalnum() or char in "-_." else "_" for char in value) or "row"


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m framecadence.handoff",
        description="Verify 29.97 drop-frame programme/source pairs in a cut handoff sheet.")
    parser.add_argument("sheet", type=Path, help="Handoff sheet (.json or .csv)")
    parser.add_argument("--project", "-p", required=True, type=Path, help="FrameCadence project JSON")
    parser.add_argument("--report", type=Path, help="Write the full report as .json or .csv")
    parser.add_argument("--issue-dir", type=Path,
                        help="Write a verified programme reference ZIP per matching row here")
    parser.add_argument("--strict", action="store_true",
                        help="Exit with status 1 when any row is not verified")
    args = parser.parse_args(argv)
    try:
        from .exchange import load_project
        project = load_project(args.project)
        sheet = load_handoff(args.sheet)
        report = verify_handoff(project, sheet)
    except (OSError, ValueError) as error:
        print(f"handoff: {error}", file=sys.stderr)
        return 2
    print(report_text(report))
    if args.report is not None:
        write_report(args.report, report)
        print(f"Report written: {args.report}")
    if args.issue_dir is not None:
        args.issue_dir.mkdir(parents=True, exist_ok=True)
        for result in report.results:
            if result.reference_allowed:
                output = args.issue_dir / f"{_safe_filename(result.row.id)}-reference.zip"
                issue_pair_reference(output, project, result)
                print(f"Reference issued: {output}")
    if args.strict and any(result.status != MATCH for result in report.results):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
