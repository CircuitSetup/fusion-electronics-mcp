# Offline footprint editing

Use the six local MCP tools with UTF-8 EAGLE XML `.lbr` files. No running Fusion session is required. Source libraries, board files and review records stay untouched. A proposal lives in the returned `plan` object, so another process can reopen it with the same files.

## Edit an existing package

1. Call `inspect_footprint(source_lbr_path)` with an absolute local file path. Call it again with an exact `package` name to see the pads, object indices, devices and connections. Retain `source_sha256`.
2. Call `edit_footprint(source_lbr_path, source_sha256, package, changes, evidence_path)`. Omit `evidence_path` for an early geometry preview. An empty change list lets you check the existing footprint.
3. Pass the returned `plan` to `preview_footprint`. It returns inline SVG or writes `preview.svg` and `validation.json` if given a fresh `output_directory`. Compare the original pad outlines with the proposed copper. If the edit repairs invalid geometry, the preview may flag the original overlay as unavailable. Check the top view, pin numbering, origin, pad sizes and the first pair's pitch and edge gap.
4. Run `validate_footprint(plan)`. Review the findings and `manual_checks`. Rebuild the proposal if the library or evidence content changes. An explicit review of the same evidence can be added without changing the plan.
5. Call `export_footprint(plan, expected_candidate_sha256, output_directory)` with the reviewed `candidate_sha256`. The tool rechecks the inputs and publishes `footprint.lbr`, `preview.svg` and `validation.json` together under the [compiler workspace](offline-compiler.md). Use a new directory for each export. The library SHA-256 is the candidate hash for the offline compiler.

For example, these changes centre two horizontal 0.45 × 0.55 mm pads at the origin with a 0.40 mm gap. Confirm the dimensions against the actual part before use.

```json
[
  {"pad":"1", "x":-0.425, "y":0, "dx":0.45, "dy":0.55},
  {"pad":"2", "x": 0.425, "y":0, "dx":0.45, "dy":0.55}
]
```

Choose how the copy should handle the existing device.

- By default only the selected package changes. Every device using it must match the evidence. Existing package names, symbol connections, technology attributes and model declarations remain in the library.
- Set `variant` to `{"deviceset":"CAP","device":"","new_device":"SMALL","new_package":"C_SMALL"}` to keep the original and clone one device with the same mapping. Use the new package name in the evidence.
- Set `new_part` to `{"deviceset":"NEW_CAP","prefix":"C"}` to copy the geometry and build a complete device and symbols from evidence. Use a new package name in the evidence. This works for a package with missing symbol pins. Add any missing physical terminals explicitly. New packages have no inherited managed identity or 3D association.

Use one selector per change. Coordinates and sizes are in mm. Positive Y points up. `rot` is a numeric angle in degrees. SMD `roundness` is a whole percentage from 0 to 100.

| Change | Example |
|---|---|
| Set a drilled pad | `{"pad":"1","drill":0.8,"diameter":1.5,"shape":"round"}` |
| Set a straight plated slot | `{"pad":"2","shape":"slot","drill":0.6,"slotLength":1.7,"diameter":1,"rot":90}` |
| Set SMD properties | `{"pad":"EP","cream":"no","stop":"yes","roundness":10}` |
| Add an electrical pad | `{"add":"smd","name":"7","layer":1,"x":2,"y":0,"dx":1,"dy":0.5}` |
| Add a locating hole | `{"add":"hole","x":3,"y":0,"drill":1}` |
| Add a paste aperture | `{"add":"rectangle","layer":31,"x1":-0.3,"y1":-0.3,"x2":0.3,"y2":0.3}` |
| Set a wire endpoint | `{"index":4,"x2":1.8,"y2":1.6}` |
| Replace a straight-sided polygon | `{"index":5,"vertices":[[-1,2],[1,2],[0,3]]}` |
| Remove a non-pad drawing object | `{"index":6,"remove":true}` |

Indices refer to the original objects throughout the batch. Electrical pads cannot be renamed or deleted by an edit. Supported artwork includes wires, circles, rectangles and polygons on silk, mask, paste, keepout, restrict, milling and documentation layers. Use the package's exact layer numbers. Separate circular mounting holes have no symbol pins.

For a slot, `drill` is tool width and `slotLength` includes both round ends. The land width `diameter` must exceed the tool width. The example gives 1.1 mm of tool travel and a 1.0 × 2.1 mm obround land with its long axis along Y. Record `shape="slot"`, `drill_mm`, `diameter_mm`, `slot_length_mm` and `rotation_deg` in the pad evidence. The drawing angle is modulo 180°. The compiler checks the web between swept drills against `mdDrill`.

## Supply pin and drawing evidence

Use the [datasheet workflow](datasheet-workflow.md) to identify the exact orderable part and manufacturer drawing. The installed schema path is returned by `get_datasheet_workflow`. Prepare [pin evidence JSON](../library/pin-evidence.schema.json) with the local source path, SHA-256, revision and page references. Resolve relative source filenames beside the evidence file.

- Transcribe **every electrical terminal** from the pin table independently of the used nets, including uninvoked gates, exposed pads, unused inputs and repeated functions. Use one unique gate and pin pair per physical pad. For example, use `GND@2` and `GND@5` with `datasheet_name` set to `GND` on both. Keep the manufacturer's direction on unused terminals. Give NC and DNC terminals direction `nc` and no net. Use intent `exposed_pad` for an exposed terminal.
- Record the recommended copper pattern independently in `land_pattern.pads`, keyed by physical pad name. Coordinates are offsets from `anchor_pad`. Include kind, X, Y and width and height for each SMD or shape, diameter and drill for each plated pad. The default SMD layer is 1. Use a number or a manufacturer-specified [minimum, maximum] range. For a separate drawing include its own source, SHA-256, revision and pages.
- For axis-aligned SMDs, record width and height along the drawing axes. For oblique SMDs, supply the local pad dimensions before rotation and the drawing's `rotation_deg` modulo 180. For two aligned SMDs on the same layer, an optional `land_pattern.gap_mm` checks the edge gap independently of the size and position ranges.
- Alternatively use `land_pattern_profile` with a supported `id` and `package_source` confirming the exact package. The same evidence review and source hash checks apply. An unmarked generic library package is checked only against the supplied MPN. Conflicting library MPNs block export.
- Begin with `reviews: []`. Draft measurements can reveal mismatches. After a human has checked the exact pin table and drawing, use `record_pin_evidence_review` with the returned `plan.evidence_sha256`, the explicit decision and the reviewer's name. These tools compare the supplied transcription and source hashes. They cannot independently establish that the transcription captured every row in the PDF.

## Generate a package

Call `create_footprint(family, dimensions, evidence_path, deviceset, prefix)` with an absolute evidence path. It creates a plan for a standalone library including all gates, pins, connections and the MPN. Use the same preview, validation and export steps as for edits. The examples below are synthetic geometry for understanding the inputs.

| Family | Required dimensions | Placement |
|---|---|---|
| `passive` | `dx, dy, gap` | Two pads, left to right |
| `soic` | `pins, pitch, span_x, length, width` | Even pin count, down the left side then up the right |
| `sot` | Same as SOIC | 3, 5, 6 or 8 terminals. The three-pin part uses left Y offsets ±pitch and right Y of zero. The five-pin part omits the centre right position. |
| `qfn`, `qfp` | `pins_x, pins_y, pitch, span_x, span_y, length, width` | Per-side counts. Start at upper left and traverse left, bottom, right, top. |
| `connector` | `rows, columns, pitch` and `row_pitch` for multiple rows. Use `drill, diameter` with optional `square_first` or use `dx, dy` for SMD. | Left to right, top row first |

Spans are centre distances between opposing pad rows. Length extends radially and width runs along the row. Supply `names` in physical placement order when numbering differs from 1 through N. A central exposed pad has its own name. The optional `body` and `courtyard` dimensions are [width, height] on layers 51 and 39. The `pin1` marker is [x, y, radius] on layer 21. Supply these details from the applicable drawing. Use `changes` for extra geometry.

```json
{
  "pins_x":2, "pins_y":2, "span_x":4, "span_y":4,
  "pitch":1, "length":1, "width":0.4,
  "body":[4,4], "courtyard":[6,6], "pin1":[-2.4,1.4,0.15],
  "exposed":{
    "name":"EP", "dx":2, "dy":2,
    "paste":{"rows":2,"columns":2,"dx":0.7,"dy":0.7,"gap":0.2}
  }
}
```

The centred paste grid disables automatic paste on the exposed pad and creates layer 31 rectangles. When using the grid, adjust paste through the grid dimensions. Additional layer 31 edits in the same generation request are rejected. Check the coverage and window geometry against the manufacturer's stencil recommendations.

## Verification limits

Export checks nominal library geometry. Pad and hole overlap checks use conservative polygon bounds. Use explicit copper diameters for round, square, octagonal and slotted drilled pads. Custom copper and ambiguous electrical mappings require separate work. The preview omits text and 3D geometry. Verify effective mask and paste, pin-one orientation, milling, annular rings and model alignment in Fusion and the actual CAM output. Recheck routed endpoints, refill copper and run native ERC and DRC after changing a placed part. Export does not update an open board or publish a managed library.
