# FrameCadence

FrameCadence is a desktop bench for checking mixed-rate film conforms. Edit the cut list, follow individual film frames and repeated fields into the program, and hand off a reference raster with its source addresses. The two enclosed projects depict original geometric footage created in memory. No media download or encoder is required.

## Start

Requires Python 3.10 or later with Tk 8.6. On Debian or Ubuntu install `python3-tk` for the system Python. Run from this directory.

```sh
python3 -B -m framecadence
python3 -B -m framecadence examples/gate-check.json
```

The default project, **Station light study**, combines 24000/1001 fps film, a progressive 25 fps reel, and a bottom-first 24 fps reel, on a 30000/1001 fps program. **Gate edge check** exercises an odd capture-field tail and a 50 fps source.

## Work a cut

1. Enter program frame **2** and choose **Go**. The program image uses alternating rows from reel A film frames 1 and 2. The adjacent source panel shows an unmixed film frame. **Next** and **Previous** change only that source panel.
2. Choose **Next cut**. The first frame of *crossing* is 20. Click *canopy* in the cut list, enter **2** beside **Roll following cut by**, and choose **Roll**. The cut moves to 22. From 22 onward the right shot retains its original source addresses. A roll that exhausts a source or empties a shot leaves the current project intact.
3. With *crossing* active, edit **Speed ×** or the native source-in and choose **Apply shot**. The editor accepts fractions like `3/2`. To append a shot, choose **New shot** and give it a distinct ID.
4. On **Reel cadence**, select a reel and edit its repeating field counts or its first field. Setting a blank cycle makes it progressive. Native source-ins remain numeric addresses in the newly interpreted reel and the change is validated across all the reel's shots. Film, field and program addresses are all zero-based.
5. **Save project** writes a JSON workfile. **Export frame** writes a ZIP with `reference.ppm` and `reference.json`. The record includes exact clocks, the shot, the reel, a digest of the editable project, scan rows by field parity and the image digest. **Inspect reference** checks the recorded image digest and shows the raster. Open a saved project to reconstruct the cut list and edit again.

A program slot samples from the left edge of its time interval. Each shot advances by the reel's native clock rate × speed / program fps. A progressive reel has one native tick per film frame. A repeated-field reel has one native tick per capture field and a transport rate based on the mean field count in its cycle. The integer part of the address selects the first field and the following tick provides the opposite scan lines. At the end of a reel, an unmatched field is completed from the same film frame and marked as tail fill. Output implied by this model is a conform reference image, not a decoded or broadcast-ready video stream.

## Handoff pair check (29.97 drop-frame)

A cut handoff sheet (剪接交接单) writes, for each row, **two** 29.97 drop-frame clocks: the programme cell (节目格) and the source-reel cell (源卷格). Both codes can resolve to valid positions and still be the wrong source — a programme frame may mix fields from two film frames, and a source clock may land on a neighbouring field window. The handoff checker reads the pair and runs it through the same live conform engine as the bench (`Timeline.sample` + `render`); it is not a parallel checker.

The shipped six-row sheet is `examples/handoff-check.json`. In the desktop app launch `python3 -B -m framecadence examples/station.json`, choose **Handoff check…** in the header and open `examples/handoff-check.json` in the panel (the check always runs against the project open in the bench). Run the checker headless:

```sh
python3 -B -m framecadence.handoff examples/handoff-check.json \
  --project examples/station.json \
  --report /tmp/handoff-report.json \
  --issue-dir /tmp/handoff-refs
# add --strict to exit 1 when any row is not a clean match (load/read errors exit 2)
```

The sheet is JSON with schema `framecadence.handoff/1` and `rows` of `id`, `kind` (`entry` or `supplement`; Chinese aliases `补行`/`补充行`/`附加行` are accepted), `program_tc`, `source_reel`, `source_tc`, optional `note`, and optional top-level `project` / `project_sha256` locks. A CSV with English or Chinese headers (`行号,类型,节目时间码,源卷,源时间码,备注`) works too; `--report` writes JSON (`framecadence.handoff-report/1`) or a BOM-prefixed CSV.

Window and verdict rules:

- **Drop jumps keep both windows.** 29.97 drop-frame numbering skips labels `MM:00:00` and `MM:00:01` in every minute whose number is not a multiple of ten. A written skipped label such as `00:01:00:00` is not guessed: the checker retains the two real flanks — index 1799 (`00:00:59:29`, reason `drop-before`) and index 1800 (`00:01:00:02`, reason `drop-after`) — and evaluates both. Every-ten-minute labels such as `00:10:00:00` are canonical (index 17982).
- **Out-of-range codes keep two windows too.** A canonical code outside the programme or reel keeps the written (unresolved) window and adds the nearest in-range edge window, with the reel's tail-fill field resolved when needed. An agreement reached only through that edge clamp is reported as evidence but the row stays `out_of_range` and cannot issue a reference: the written pair itself did not address the cell.
- **Native-field level, field by field.** Each retained source window maps its clock through the exact rate relation (`df_index × reel.unit_rate / 30000/1001`); for a cadenced reel the window carries the field pair. Every field the programme sample actually consumes is compared by `(native unit, film frame, parity)` identity **and** by the matching parity's raster row bands. Mixed-field programme frames (for example station frame 2: reel A film 1 top/even rows + film 2 bottom/odd rows) check both fields independently. This catches the panel trap in `H02`: the written source `00:00:00:01` resolves to ticks 2–3 (unmixed film frame 1, exactly what the source panel shows) — its top rows even match the real top band because both come from film 1, but the native unit/take address differs and the bottom rows differ, so the row is a mismatch.
- **Verdicts and gating.** Each row is `match`, `mismatch`, `out_of_range` or `invalid`. A `match` requires a retained window pair whose reel, every native-field identity and the full assembled raster all agree; only then is `reference_allowed`. **Issue reference…** (or `--issue-dir`) writes the standard `framecadence.reference/1` ZIP (`reference.json` + `reference.ppm`, digest-verified by the existing Inspect-reference flow) with the pair evidence embedded under the new `handoff` key — both written codes, the windows that agreed and their reasons, per-field checks and the verdict. Issuance raises/refuses for every non-match row.
- **Failed rows name the actual cell.** A mismatch report states the programme frame and shot, the reel, the real native ticks/fields with film frames and takes (including tail fill), the assembled raster SHA-256, and the corresponding 29.97 source clock (for station frame 2 that is `00:00:00:02`, ticks 4–5).
- **补行 are isolated.** `kind: "supplement"` rows (补行) are checked as their own pairs and counted separately; they are never aggregated as an extra or alternative source for another row. A wrong main row stays a mismatch and cannot be certified by a correct 补行 for the same programme frame.

In the desktop bench, choose **Handoff check…** in the header, then **Open sheet…**. The check runs against the project currently open in the bench (the sheet's `project` title and optional SHA-256 must match). The row tree shows verdict and issuance permission; the evidence pane lists every retained window and every field check with ✓/✗. **Show pair in bench** seeks the existing programme/source review to the row's frame; **Issue reference…** is enabled only for a matching row; **Export report…** saves the full JSON/CSV report.

The example sheet's six rows demonstrate all of this: `H01` mixed-field match through `00:00:00:02`; `H02` the locatable-but-wrong `:01` trap; `H03` the 25 fps progressive reel B mapped from the 29.97 clock to film frame 4; `H04` the `00:01:00:00` drop jump on a 68-frame programme (both flanks out of range); `H05` a source clock at tick 300 against reel A's 105 ticks (written + edge retained); `H06` a correct 补行 that matches but is counted and kept separate.

## Checks

```sh
python3 -B -m unittest discover -s tests -p 'test_*.py' -v
python3 -B -m unittest tests.test_handoff -v
xvfb-run -a -s '-screen 0 1280x900x24' python3 -B -m unittest tests.desktop_flow tests.proof_flow tests.handoff_flow -v
```

The first command needs no display and covers the conform, project/reference contracts and the handoff arithmetic, sheet decoding, verdicts, issuance and CLI (40 tests). The Xvfb command drives the existing workbench edit/export flow, the colour-proof desk and the handoff window (open sheet, inspect the trap and jump rows, drive the bench, issue and read back a reference). On a graphical desktop run the `*_flow` modules directly with `python3 -B -m unittest tests.desktop_flow` etc.

## Colour proof desk

Open **Colour proof…** from a programme frame. The desk uses the conform as it was when opened. Changing the look or scope limits leaves the main editing session alone.

- Use **Picture and levels** to compare the actual assembled raster against the adjusted picture. Inspect channel histograms, the luma waveform, limit excursions, or a pixel probe. Save the channel levels and inspection limits in a setup file.
- **Range checks** measures the selected programme frames. Open a row to see its picture with the recorded look. The shot summary compares original and adjusted exposure counts; a sampled frame in the plot can be reopened. Save a measurements CSV, portable ZIP, or standalone HTML proof.
- **Probe route** measures named pixel neighbourhoods across the same frame selection. **Proof notes** records review findings separately from the editable conform.

Use **Open portable proof…** to reopen a proof ZIP and reproduce its look from the packaged raster. Share the HTML proof to inspect the same sample frames in a browser. Run the optional desktop checks by selecting the `*_flow.py` pattern.
