# Fusion Electronics MCP & AI PCB Builder

Build complete PCB candidates with an AI coding assistant using the **offline EAGLE compiler**. The assistant writes a JSON design spec, then compiles the schematic, board outline, and component placement, routes the board, and reviews HTML/SVG previews and validation results. All of that runs with Fusion closed.

**Start offline for new boards and substantial edits.** For an existing Fusion design, verify the revision, matching board and schematic, and DRC baseline first. Use live MCP for targeted edits to the active design, importing reviewed candidates, and native checks. [Choose the workflow](docs/offline-compiler.md#choose-the-workflow)

- [Build a new board offline](#build-a-new-board-offline)
- [Keep a project and compare revisions](docs/offline-compiler.md#keep-a-project-and-compare-revisions)
- [Features](#features)
- [Quick start](#quick-start)
- [Documentation](#documentation)
- [Configuration](#configuration)

![Dual CRPS power-supply backplane designed with Fusion Electronics MCP](docs/images/crps-3d.png)

*A dual CRPS power-supply backplane built with this server, from schematic capture through placement, routing, and manufacturing review.*

<table>
<tr>
<td width="50%"><img src="docs/images/crps-schematic.png" alt="Backplane schematic"><br>Schematic</td>
<td width="50%"><img src="docs/images/crps-layout.png" alt="Routed backplane PCB"><br>PCB layout</td>
</tr>
<tr>
<td width="50%"><img src="docs/images/crps-installed.png" alt="Backplane installed with two power supplies"><br>Installed board</td>
<td width="50%"><img src="docs/images/crps-jlcpcb-preview.png" alt="JLCPCB component placement preview"><br>Assembly preview</td>
</tr>
</table>

## Features

- **Offline PCB builder for AI tools:** Compile a JSON design spec, local templates, and libraries into paired `.sch` and `.brd` files. Plan and review routing, validate the candidate, and import the reviewed result into Fusion.
- **Offline layout repair** reconnects moved or added parts on a saved Fusion board. It compares local trace shifts, same-layer detours and layer changes, and records the chosen widths, vias and moved parts. [Repair a saved layout](docs/offline-compiler.md#repair-a-saved-layout)
- **Schematic design:** Place parts and multi-unit symbols, organize functional blocks and sheets, and connect pins with continuous right-angle wires. Preview batch edits and reusable circuit blocks before applying them.
- **Placement and routing:** Arrange support components around ICs, align inline parts, and move components in batches. Route individual nets, differential pairs, parallel buses, and remaining connections; add copper pours, ground vias, and stitching.
- **Keepouts:** Route around supported package and board restrictions, define explicitly authorized header connection corridors, and preflight library keepout changes. Corridors affect offline planning only and do not waive native DRC.
- **Design checks:** Inspect parts, nets, placement, ERC/DRC findings, annular rings, solder mask, and pour clearances. Check differential-pair lengths, estimate impedance and trace widths, and compare designs with reviewed datasheet evidence and project requirements.
- **Controlled impedance** sizing and routing use a [verified manufacturer stackup](#match-trace-impedance). Check local width, pair spacing, layer changes and return-plane coverage on saved traces.
- **Power integrity:** Estimate DC voltage drop and locate current-density peaks across traces, pads, filled planes, and plated barrels. [Check a power rail](#check-a-power-rail)
- **Parts and libraries:** Search Fusion libraries and the local component catalog. Create symbols and device mappings from KiCad footprints, add package variants and STEP models, and update parts and models in existing designs.
- **Design reuse:** Import schematic connectivity, placement, and routing from KiCad boards. Reuse reviewed circuit blocks with explicit ports and separate internal nets.
- **Manufacturing preparation** — Use bundled JLCPCB rules and two-, four-, and six-layer stackups. Inspect a CAM preset, export a native Gerber ZIP, and check it against the design, including plated slots. Export BOM/CPL files and check assembly orientation.
- **Fusion automation and inspection:** Run reviewed ULPs and trusted scripts, manage add-ins, inspect selections and commands, and read lifecycle events. Inspect 3D bodies and measure interference and clearance.

List the available tools with:

```bash
fusion-electronics-mcp tools
```

## Quick start

### 1. Install the server

Requires **Python 3.12+** and **Git**. Live editing and native import also require Autodesk Fusion desktop on Windows or macOS. CircuitSetup server **0.10.0** bundles add-in **0.16.0** for native check evidence, assembly variants and CAM exports.

```bash
git clone https://github.com/CircuitSetup/fusion-electronics-mcp.git
cd fusion-electronics-mcp
python -m pip install .
fusion-electronics-mcp --version
```

The base install includes offline HTML/SVG previews. To add live board rendering and PDF inspection:

```bash
python -m pip install ".[render,documents]"
```

### 2. Connect your MCP client

Register `fusion-electronics-mcp` as a local stdio server. For clients that use an `mcpServers` configuration:

```json
{
  "mcpServers": {
    "fusion-electronics": {
      "command": "fusion-electronics-mcp"
    }
  }
}
```

Use the executable's absolute path if your client cannot find it on `PATH`. In Claude Code, you can register it with:

```bash
claude mcp add fusion-electronics -- fusion-electronics-mcp
```

### 3. Connect Fusion

Skip this step for offline work.

```bash
fusion-electronics-mcp install-addin
```

In Fusion, open **Utilities > Add-Ins > Scripts and Add-Ins**, select **FusionElectronicsMCP** on the **Add-Ins** tab, and click **Run**. Enable **Run on Startup** if desired.

Run `fusion-electronics-mcp doctor`, then call `get_context()` from your MCP client to confirm the connection and active design.

When updating, reinstall the package, run `install-addin --force`, stop and restart the add-in, and reconnect your MCP client. Fusion's built-in MCP server is also supported for compatible live operations; paired import requires the bundled add-in.

## Workflows

### Build a new board offline

For a design you plan to revisit, use `start_project` with a pinned spec or candidate. Use
`prepare_design_edit` to work on a saved board and schematic. Then open the HTML from
`review_design` in a browser. Select a net or pin to trace it between the schematic and board.
Check the open connections alongside the validation result. A board can pass required checks
and still have unrouted nets. [Project walkthrough and CLI commands](docs/offline-compiler.md#keep-a-project-and-compare-revisions)

Give your AI assistant the [detailed offline compiler instructions](docs/offline-compiler.md) and the [LED switch example](tests/fixtures/compiler/minimal/design.json). Have it draft the design spec, run the compiler from the terminal, and iterate on placement and routing using the preview and validation report.

1. **Prepare the specification.** Choose the fabricator and stackup, and save the design rules in the empty board template before placement or routing. Define the outline, parts, placements, and nets. Pin the template pair and local `.lbr` files by absolute path and SHA-256. The compiler records the template and output rules in `drc-baseline.json`.
2. **Compile.** Run `compile-candidate` with matching Fusion `.fsch` and `.fbrd` templates to generate a validated native pair, a preview, a validation report, and a manifest. EAGLE XML templates are supported for `.sch` and `.brd` output.
3. **Route and review.** Use `route-candidate` to plan routing, inspect its preview and diagnostics, then promote the saved result to a new candidate. Keep each manifest path and its returned hash together.
4. **Validate and import.** Use `render-candidate` and `validate-candidate` to review the final preview and findings. Required `fail` or `unverified` findings block import. Set `routing.require_fully_routed` when all connections must be routed.

Pass the final manifest path and hash to `import_eagle_candidate` through MCP. If your assistant uses MCP for the build itself, the offline tools below run the same compiler with Fusion closed. Call `get_offline_compiler_workflow()` to locate the schema and workspace, then use a fresh output directory within that workspace.

The compiler places eligible two-pad passives in pin order near their ICs. It tries the board grid first, checks nearby escape paths and can stagger a crowded row. Set `optimize_placement` to `false` on a placement to opt out. Schematic symbols and wires use a 50 mil grid by default. You can [compare approved smaller passives](docs/offline-compiler.md#compare-smaller-passives) before selecting a revision.

Declare power and ground pours before routing so the router can favor signal paths beside ground and avoid cutting up planes. Use per-net `allowed_layers` to reserve layers and `current` to size traces from the documented load. Tight channels can use a finer routing grid under the same design rules.

The router groups related signals and prefers close parallel runs where nearby copper allows. Use `route_group` for custom groups and `sensitive` to request extra separation. New vias use Auto diameter and a drill sized from trace width and board rules. See [placement and routing guidance](docs/offline-compiler.md#routing-limits-and-saved-jobs).

| Step | MCP tools |
| --- | --- |
| Compile | `compile_eagle_candidate` |
| Plan and publish routing | `plan_eagle_candidate_routing`, `promote_eagle_candidate_routing` |
| Review | `render_eagle_candidate`, `validate_eagle_candidate` |
| Import | `import_eagle_candidate` |

Before import, save all open Fusion documents and clear pending edits and dialogs. Supply the reviewed manifest and hash, the active project ID, an existing destination folder, an unused design name, and one fresh 32-character lowercase hex request ID.

For `pending`, follow `next_action` and resume with the same arguments. Windows supports automated native file selection; on macOS, select the returned staged schematic and board. `saved_linked` confirms completion. For `state_unknown`, inspect `get_eagle_pair_import_status(request_id)` and Fusion before continuing.

After import, refill polygons where needed, run native ERC/DRC, and inspect airwires, footprints, placement, routing, and 3D models. Offline validation does not replace native or manufacturing review.

### Work on an existing Fusion design

Open the design and call `get_context()` to confirm the document and editor. Use `get_eagle_command_guide()` for supported tools, Electronics commands, and scripts.

For several lookups, call `inspect_parts_and_nets(refs=["U1", "C2"], nets=["VCC", "GND"])`.
It reads the board and schematic once per request and returns the same details as `get_part`
and `get_net`. Use up to 100 exact names in total. The result lists missing names separately
and reports which documents were available. Pass `expected_document_id` from
`get_context().active_document.document_id` to reject a switch since your last read.

With add-in 0.14.28 or later, call `get_fusion_events()` to follow document creation, tab and workspace
changes, save progress and completed uploads. Check `supported_events` for hooks available in
your Fusion build. Pass the returned `session_id` and use `next_after_seq` as `after_seq` on
the next call. Refresh context if `reset` or `dropped` is true.

The latest change from Fusion's Select command appears separately in `selection_change`.
When its `revision` changes within the same session, use `get_fusion_selection()` for details.
A count of zero means the selection cleared. Always check the live document before editing.

For reviewed schematic changes:

1. Call `preview_schematic_edits` or `preview_circuit_block` to generate a preview and plan without changing CAD.
2. Review the proposed sheets, wiring, pin mappings, and before/after changes.
3. Explicitly authorize the exact plan, then apply it with `apply_schematic_plan`.
4. Review the result and run schematic checks and ERC before saving.

Plans reject changed source state and verify each operation. Applying a plan does not save the design. If a timeout, dialog, or mismatch returns `state_unknown`, inspect the result before retrying or undoing. This preview/apply workflow applies to the designated plan tools; other tools retain their own interfaces.

Example requests:

- “Review the schematic for unconnected power pins and wiring problems.”
- “Place the decoupling capacitors around U1 and show the proposed placement.”
- “Check the USB and Ethernet differential-pair lengths and impedance.”
- “Route USB_DP/USB_DN as a 90-ohm pair, matched to 0.1 mm.”
- “Inspect my four-layer CAM preset, export the active board to a new Gerber ZIP, and check the USB-C shield slots.”

### Restyle PCB text and check connector labels

Use absolute paths to local `.brd` or `.fbrd` files for the two read-only tools below. Select each standalone text by its origin and layer, even when the same words appear elsewhere. Component labels must already be smashed.

```python
targets = [
    dict(text="GND", x_mm=12, y_mm=21, layer="bottom_silk"),
    dict(ref="J1", label="NAME"),
]
plan_text_style(before_path, targets, font="proportional")
plan_text_style(before_path, targets, font="proportional", readback_path=after_path)
check_pin_labels(after_path, [
    dict(ref="J1", pad="3", net="GND", text="GND", layer="bottom_silk", dx_mm=2, dy_mm=0),
])
```

The first call previews commands. The second checks the exported drawing for only the requested style changes. An omitted font means proportional. On the active PCB, `set_text_style(targets, font="proportional")` applies the batch and checks a fresh export. Other choices include `font="vector"`, `font="fixed"`, or a Custom `font_family`. Supply `size_mm` to change height. Use `label="VALUE"` for a smashed value.

Fusion can silently skip labels on parts excluded from the active assembly variant. For smashed labels the live tool checks Fusion's active variant against the export before dispatch and during verification. An unpopulated target blocks the whole batch. A default DNP part needs an explicit `populate="yes"` override for the active variant. The offline plan names blocked labels in `live_blocked` and withholds the commands.

Automatic rollback requires evidence of a text style edit. If the board, variant or editor settings drift, inspect the PCB before retrying. A multi-step rollback stops if an undo fails to reduce the remaining style changes.

To produce verified `.brd` XML bytes in memory while preserving the variant and population flags, use the Python helper.

```python
from fusion_mcp.board_text import apply_text_style, read_board

edited_xml = apply_text_style(read_board(before_path), targets, font="proportional")
```

The pin check uses the pad's actual signal contact and its rotated, mirrored board position. The example expects the text origin 2 mm to the right of pad 3 in board coordinates, within 0.001 mm. Check printed glyph clearance separately.

### Match trace impedance

Start with the manufacturer's stack for the exact build you intend to order. The MCP checks the source files and the saved Fusion stack on every call. You supply the reviewed manufacturer data and confirm that it applies to the order. For routing and detailed checks, install `python -m pip install ".[power]"` in the server environment.

1. Activate the PCB. Choose a matching `.edru` or `.estackup` from `list_design_rules()` or supply one from your manufacturer. Compare bundled presets with the [current JLCPCB stackup table](https://jlcpcb.com/impedance).
2. Call `prepare_layer_stack(stackup_file, layer_roles, rationale, source_url)` with the inspected HTTPS source. Keep the original file, the returned preset and its `plan_file` together. Assign one role per copper layer from top to bottom. References use physical positions starting at 1. The four-layer example below assumes both inner planes are GND.
3. Open the returned `file` in Fusion's **Layer Stack Manager → Layer Stack → Open Preset File** if the stack needs changing. Apply it, create or check the reference planes, refill and save. Run `check_layer_stack(plan_file)` and resolve any mismatch.

```json
[
  {"role": "signal", "references": [2]},
  {"role": "ground", "net": "GND"},
  {"role": "ground", "net": "GND"},
  {"role": "signal", "references": [3]}
]
```

Use the actual net names, pad names and board coordinates in millimetres. These calls show independent examples.

```python
match_impedance(plan_file, ["RF"], 50, layer="top")
route_impedance(plan_file, ["RF"], 50, from_pad="U1.2", to_pad="J1.1")
route_impedance(plan_file, ["USB_DP", "USB_DN"], 90, centreline_mm=[[1, 0], [19, 0]])
check_trace_impedance(plan_file, ["TX_P", "TX_N"], 100, tolerance_pct=5)
```

`match_impedance` returns a width and, for a pair, an edge-to-edge gap. Set `grid_mm` (default 0.005), width and gap bounds to suit the fab. Supplied minima can tighten the board and rule-file limits. If no legal dimensions meet `tolerance_pct` (default 5), the result is `no_match`.

`route_impedance` calculates the dimensions and previews a route on one layer for unrouted two-pad nets. Pairs use an outer-layer centreline in positive, negative net order. Review the preview and repeat with `dry_run=False` to write and check the result. The tool leaves saving to you. It blocks routes across gaps in the reference plane or without usable saved fill. It does not rip up copper, add vias or narrow a trace to escape a pad.

Refill, run native DRC, save and call `check_trace_impedance`. Inspect each segment for neck-downs, impedance excursions, pair spacing and gaps in the reference copper. Inspect transitions for via stubs and nearby return vias. The default `return_via_radius_mm` is 1. A nearby via is a candidate for inspection. Missing or unsupported fill remains unverified.

The IPC-2141 estimates cover plain microstrip and symmetric stripline with adjacent planes. Pair spacing is sampled along each trace. Solder mask, coplanar coupling, via impedance and electrical return continuity need separate verification. Confirm final dimensions and tolerance with the manufacturer.

### Check a power rail

Install the solver with `python -m pip install ".[power]"` in the MCP server environment. Call `check_power_rail` with the source and load pads and their simultaneous DC currents. For example:

```json
{
  "source": ["J1", "1"],
  "return_source": ["J1", "2"],
  "loads": [
    {"pad": ["U1", "3"], "return_pad": ["U1", "4"], "current_a": 0.8},
    {"pad": ["J2", "1"], "return_pad": ["J2", "2"], "current_a": 0.4}
  ],
  "via_plating_um": 25,
  "temperature_c": 60,
  "max_drop_mv": 50,
  "max_density_a_mm2": 70
}
```

Use the project's load case, copper temperature, fabrication plating and acceptance limits. The tool reads the saved open Fusion board or an explicit `board_path`. Save current native fill to include pours. For plated transitions use the board's physical stackup or pass its matching `stackup_file`. Through-hole terminal current is applied on the side where the part is placed.

The result reports each load's supply and optional loop drop, per-layer density peaks, barrel current and peak locations in board coordinates. It returns `unverified` when the geometry is incomplete, the finer mesh leaves current-carrying copper unrefined, the meshes disagree, or their estimates straddle a limit. Set `mesh_mm` no larger than the narrowest terminal pad. A barrel that intersects a board edge, cutout, or non-plated hole also leaves the result unverified. Omitting the return pads gives supply-only drop. The calculation assumes uniform copper temperature and distributed pad contacts. Thermal rise, switching transients, connector contact resistance and sub-mesh current crowding require separate evidence.

### Import a local EAGLE schematic and board

For an existing pair, use `start_eagle_pair_import` with absolute, same-directory, same-basename `.sch`/`.brd` paths, their SHA-256 hashes, and an explicit destination. Save all open documents first and use one fresh request ID throughout.

Select the staged schematic and board in Fusion, then call `finish_eagle_pair_import`. The importer verifies connectivity and linked document identities before saving. Check progress with `get_eagle_pair_import_status`; an uncertain result must be resolved before starting another import. Hierarchical EAGLE modules are unsupported.

## Libraries and datasheets

Use `search_fusion_libraries` to search Fusion's locally indexed libraries, including inactive entries. Download missing libraries and activate the selected library in Library Manager before placement. `search_library` searches the MCP's separate JSON component catalog.

The [offline footprint editor](docs/footprints.md) edits local EAGLE XML libraries and generates passives, SOIC, SOT, QFN, QFP and connector footprints. Inspect the dimensioned SVG and verify every terminal against reviewed manufacturer evidence before exporting a new `.lbr`.

For KiCad conversion, use a verified footprint with `create_library_part`, then insert it into an active Fusion library with `insert_library_part`. Save the library before attaching a STEP model where supported, and close it before placing its parts.

Custom definitions support grouped pins, multiple units, package variants, and datasheet references. Multi-unit parts require gate-qualified pins and explicit unit placement. Automatic block layout does not support them.

`create_library_part` gives each electrical pad a separate symbol pin, including unused pins, NC/DNC terminals and exposed pads. Repeated labels get distinct identifiers such as `GND@2` and `GND@5`. Leave unused pins unwired. Use `check_datasheet_pins` and `check_project_requirements` to compare the design with reviewed evidence. Missing, stale, or unreviewed evidence cannot pass.

`check_datasheet_pins` and `check_design_requirements` also compare a placed footprint with a stored standard package profile or a reviewed exact-part drawing. They report mismatches and unverified dimensions. See the [datasheet workflow](docs/datasheet-workflow.md#check-the-placed-footprint).

Keep project-specific definitions and evidence outside the public repository. Set `FUSION_MCP_LIBRARY` for the default catalog, or pass `library_directory` for a single call.

Optional [Ground Plane Studio libraries](https://github.com/groundplane-studio/fusion-libraries) provide parts, JLCPCB attributes, frames, and power symbols. Upload their `.flbr` files to a Fusion project and enable them in Library Manager. Any compatible library can be used.

See the [datasheet workflow](docs/datasheet-workflow.md) for sourcing parts, inspecting documents, recording requirements, and preparing stackups.

## Manufacturing review

Use the bundled add-in **0.16.0** for these checks. Older add-ins lack the pinned probe, guarded variant commands or saved timestamp needed by some checks. Test these workflows on a disposable linked design first.

### Before CAM

**Select an existing assembly variant** from the active schematic. Preview `set_assembly_variant(expected_document_id=schematic_id, variant="SCREWLESS")`. Repeat with `dry_run=false` to apply. Use `variant=""` for the base variant. With `dnp_refs` omitted, an unknown name fails before any command, and selecting the current name sends no command. Check the reported exclusions against the BOM, CPL and stencil.

Only supply `dnp_refs=["J1"]` with a new name when you intend to create a variant. A partial write can leave an incomplete definition even if the previous selection was restored. Inspect both linked documents before retrying.

**Save and close the library** before calling `update_from_libraries`. Supply the board's `expected_document_id`, `refresh_parts=["J1"]` and `expected_footprints={"J1":{"path":"<absolute .lbr path>","sha256":"<reviewed digest>"}}`. The tool selects the base variant in the linked schematic, checks both editors around UPDATE and each REPLACE, and rechecks population and geometry after restoring the original selection. Unexpected notifications stop further replacements. If the original variant disappeared, inspect the documents before retrying. The tool will not recreate it.

Review `footprints` and `library_versions` before saving. Version pairs are in board, schematic order. The check resolves each board package and schematic deviceset in its own library and rejects conflicts with instance versions. When either export supplies a version, both final versions must agree and neither may go backwards. A pinned match with unchanged geometry and version can verify the current state. Only a verified change appears in `refreshed`. Unpinned parts, pad mismatches or conflicting revisions prevent `ok=true`.

**Set fixed mask expansion** by passing `mask_expansion_mm`, `source_edru_path` and `source_sha256` to `edit_design_rules` with a native DRC SAVE file. It writes a new file offline. Review rule 34's `minimum`, `maximum` and `absolute` along with `mlMinStopFrame` and `mlMaxStopFrame`. Verify a DRC LOAD and SAVE round trip on a test board.

**Check via openings** independently of the legacy `alwaysstop` flag. This flag alone cannot establish Auto, Tented or an actual opening. Check the mode in Properties, run fresh DRC, and compare the per-side `open_at_center` results in `check_gerbers`. A centre sample cannot establish full via coverage.

**Run `refill_pours` before exporting XML** and keep its `pour_evidence`. The [probe](docs/ulp-probe.md) samples live contours. Verify connectivity after refill. A silent `run_drc` or `run_erc` can only return nonempty findings after a checked transition from 0 to 1 on the same editor, document and variant, followed by two identical reads. A silent zero, unchanged status or conflicting read leaves the check unverified.

### Export and review

1. Run `inspect_cam_job(cam_job_path="board.cam", board_path="board.fbrd")` on a local Fusion Electronics JSON preset. Omit `board_path` to use the open board. Review copper, mask, paste, legend, outline, drill selections, coordinate formats and offsets. Use Auto Drill for boards with plated slots.
2. Activate the 2D PCB, finish any open CAM dialog and get the active board's `document_id` from `get_context`. Call `export_gerbers(cam_job_path="board.cam", output_path="board.zip", expected_document_id="…")`. For **native Via Stitching**, include the `native_snapshot` argument below. An open-board EAGLE export can omit generated stitches. Use a new ZIP in an existing folder and board coordinates without offsets or transforms.
3. With a pin, export repeats preflight and checks the ZIP against the saved native board **before** creating the output. Review `verification` in the result. For an independent comparison use `check_gerbers(path="board.zip", board_path="board.fbrd")`. Without a pin, run `check_gerbers(path="board.zip")` after export.

For example, record the saved project, board data-file ID, version and selected variant when obtaining the fresh local snapshot. Keep them with the SHA-256 of that exact file. Supply the active board's session `document_id` separately.

```json
{
  "native_snapshot": {
    "path": "<absolute path to saved board.fbrd>",
    "sha256": "<64 hex digits>",
    "project_id": "<project_id>",
    "data_file_id": "<data_file_id>",
    "version": 48,
    "variant": "SCREWLESS"
  }
}
```

Use `""` for the default variant. The board must be saved and unmodified. The local file must be at least as recent as the saved revision. A changed revision, missing variant evidence, incompatible geometry or failed ZIP check prevents publication. The pin is caller-supplied provenance. File timestamps alone cannot prove the origin of a copy.

On Windows, automatic confirmation requires the English CAM Export File List dialog for the temporary job with **Upload to Fusion** unchecked. On macOS, confirm the local export manually if prompted.

**Review the profile and drill files together.** `check_gerbers` includes closed Dimension (20) and Milling (46) windows from placed footprints, including rotated and mirrored arcs. It matches each exterior or cutout once across the profile and routing files. A circle coincident with a nominal NPTH is counted in `source_npth_circles`. If the CAM also machines that bore in both a profile and a drill file, verification fails. Inspect any repeated slot, drill or profile report before sending files to a fabricator.

Pinned native exports and drill separation check drill positions and slot endpoints within 0.001 mm. The general `check_gerbers` comparison allows 0.05 mm for positions. Use complete Excellon programs with an M48 header, explicit units, defined tools and M30 termination. Fusion's `FMAT,2`, `ICI,OFF`, `METRIC,TZ,000.000` header and matching `M71` after the header are supported. Unsupported machining commands or incomplete artwork leave verification unresolved.

For DNP parts the stencil check tests aperture overlap across the full land and custom paste windows, including lands with automatic cream disabled. Native `polygonshape` windows must have one simple, straight outline. The `polygonoutlinesegments` vertices must match `polygonoutlineobjects` and repeat the first vertex to close the window. Curves, holes and conflicting vertex lists remain unverified.

For USB-C shields, potentiometer tabs and other native `shape="slot"` pads, the checker compares the drill width, finished length and tool endpoints. A slot in a non-plated drill file fails. With a combined drill file, the checker looks for wider matching pad strokes on both outer copper layers. This is evidence of plating intent. Confirm the plating process with the fabricator. Curved or multi-segment Excellon slots remain unverified.

**Separate plating offline** with `split_cam_drills(board_path, board_sha256, cam_path, cam_sha256, output_path)` if the fabricator needs separate files. Use absolute local paths to a saved native `.fbrd`, its verified CAM ZIP and a new ZIP. The input must have one combined metric through-drill program. The tool checks the input, requires a unique nominal match within 0.001 mm, retains the original coordinate records, puts plated slots and vias in `drill_PTH.drl`, and writes mechanical bores to `drill_NPTH.drl`. It preserves all other file contents and checks the resulting archive before publication. A split job that repeats slots must be regenerated from the combined job.

Use `check_jlc_orientation` to compare assembly footprints and apply supported CPL rotation/offset corrections. Uncertain matches are marked `needs_review`.

Before ordering, inspect every component in JLCPCB's placement preview, including pin 1, polarity, and pad alignment. Store corrections in the library's `JLC-ROTATION`, `JLC-X-OFFSET`, and `JLC-Y-OFFSET` attributes for future orders.

### Compare a supplied 3D PCB inspection offline

Call `compare_pcb3d_geometry(board_path, board_sha256, occurrences, cylinders)` with a pinned native `.fbrd` and measurements from the same revision. Provide every placed reference designator and its package-to-PCB transform in the board coordinate frame. Use a row-major 4 × 4 matrix with translations in mm. Supply one cylinder per round drill, including vias, and the two tool-centre cylinders for each straight slot. Record diameter in mm. An illustrative inspection excerpt follows.

```json
{
  "occurrences": [
    {"ref":"SW1", "matrix":[1,0,0,10, 0,1,0,20, 0,0,1,0, 0,0,0,1]}
  ],
  "cylinders": [
    {"x_mm":10, "y_mm":21.02, "diameter_mm":0.8}
  ]
}
```

The report separates exact agreement, decimal rounding to at least three places, offsets, missing or extra items, ambiguous matches and orientation errors. Deltas are measured minus nominal. A unique locator at Y = 21.020 mm versus a nominal 21.000 mm reports `dy_mm=0.020` and fails. The 0.05 mm search radius only associates nearby discrepancies. This read-only comparison covers XY, orientation, board side and cylinder geometry. It cannot establish inspection freshness, model Z, body shape or whether a Pull completed.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `FUSION_MCP_TRANSPORT` | `auto` | `addin`, `builtin`, or automatic selection, preferring the add-in |
| `FUSION_MCP_BUILTIN_URL` | `http://127.0.0.1:27182/mcp` | Fusion's built-in MCP endpoint |
| `FUSION_MCP_LIBRARY` | Per-user folder | Component library location |
| `FUSION_MCP_SHEET_FRAME` | None | Sheet frame as `DEVICE@LIBRARY` |
| `FUSION_MCP_GROUND_SYMBOL` | None | Ground symbol as `DEVICE@LIBRARY` |
| `FUSION_MCP_POWER_SYMBOL` | None | Power symbol as `DEVICE@LIBRARY`; value follows the rail name |
| `FUSION_MCP_KEEP_FOCUS` | `1` | Restore keyboard focus after Fusion takes it |
| `FUSION_MCP_LOCK_WAIT_S` | `30` | Seconds to wait for another MCP operation |
| `FUSION_MCP_DRC_AFTER_WRITES` | `1` | Check DRC before/after writes and report new errors |
| `FUSION_MCP_UNDO_ON_NEW_DRC` | `0` | Undo writes that introduce copper DRC errors when set to `1` |
| `FUSION_MCP_EASYEDA_CACHE` | Per-user folder | Downloaded footprint cache |
| `FUSION_MCP_EASYEDA_INTERVAL_S` | `15` | Minimum interval between EasyEDA requests |

The per-user data folder is `%LOCALAPPDATA%\fusion-electronics-mcp` on Windows and `~/Library/Application Support/fusion-electronics-mcp` on macOS.

## Safeguards and limitations

- **Routing needs review.** Whole-board routing still requires guidance. Confirm critical impedance estimates with your manufacturer's calculator.
- **Verification has boundaries.** Unsupported geometry is refused or reported as unverified. Straight plated slots need explicit finished length, drill and land width for copper checks. 3D checks cover currently loaded supported solids and cannot detect missing or outdated models.
- **Checks do not certify hardware.** Pin evidence and project topology checks do not establish electrical performance, creepage, insulation, or regulatory compliance.
- **Fusion compatibility varies.** On Fusion 2706.1.14, `new_design` refuses unverifiable document links and `attach_3d_model` refuses execution by default because of a known native crash. Create, link, and save new design families manually on that build.
- **Fusion 2707.1.23.** Use the bundled add-in **0.15.0+** for command batching, autorouting, and named-net rip-up on this build.
- **The bridge is local.** The add-in listens on `127.0.0.1` with a per-session token. Compiler artifacts stay on local disk; imports save to the selected Fusion project. Optional footprint lookup downloads and caches EasyEDA data.
- **Scripts require trust.** Registered ULPs and scripts are not sandboxed. Legacy ULPs and scripts can change or save designs without guaranteed completion or rollback. Review their source before execution.
- **Uncertain operations need inspection.** Check Fusion before repeating an uncertain import, save, or autorouter operation. The dialog watchdog and focus guard are Windows-only.
- **External services are placeholders.** `request_design_review` and `get_assembly_quote` are stubs.

## Documentation

| Guide | Covers |
| --- | --- |
| [Offline compiler](docs/offline-compiler.md) | Specification, CLI/MCP workflow, routing, import, and native acceptance |
| [Fusion/EAGLE commands](server/fusion_mcp/data/eagle-command-guide.md) | Schematic, PCB, library, and script workflows |
| [Datasheet workflow](docs/datasheet-workflow.md) | Part sourcing, evidence, constraints, and stackup preparation |
| [Registered ULPs](docs/registered-ulps.md) | Source registration, reviewed edits, and legacy execution |
| [ULP probe](docs/ulp-probe.md) | Read-only inspection and result limits |
| [Architecture](docs/architecture.md) | Server/add-in design and Fusion integration behavior |

## Development

From the repository root:

```bash
python -m pip install -e ".[render,documents]"
python -m unittest discover -s tests
```

The [live tests](tests/live/) exercise a running Fusion instance. Run write tests only against disposable designs; CAD checks do not establish physical hardware performance.

## About and license

Created by [Ground Plane Studio](https://groundplanestudio.com/), a hardware development team covering industrial design, electronics, firmware, and manufacturing. [Contact the team](https://groundplanestudio.com/contact) for design, review, or production work.

Most of the code was written with Claude Code under engineering direction and review. This is an independent project, not affiliated with or endorsed by Autodesk, JLCPCB, or EasyEDA. Autodesk, Fusion, and EAGLE are trademarks of Autodesk, Inc.

Released under the [MIT License](LICENSE), without warranty. Review designs and manufacturing outputs before fabrication.
