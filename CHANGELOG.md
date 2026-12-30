# Changelog

## 0.10.0 (2026-12-30)

- Set proportional, vector or fixed fonts on standalone PCB text and smashed NAME or VALUE labels.
- Preview and verify text edits offline, including labels on unpopulated parts, while preserving assembly settings.
- Block live batches with unpopulated labels and stop rollback when the remaining text edits cannot be verified.
- Check connector legends against actual pad positions and signal contacts on both sides of the board.
- Keep saved `0.9.0` candidates readable with their original manifest hashes.

## 0.9.0 (2026-12-30)

- Bundle add-in 0.16.0. Bind native DRC and ERC findings to the intended editor and document. Require fresh evidence for silent checks and capture pour contours before XML export.
- Edit plated slots and check their obround lands, drill spacing, copper contacts, orientation and routed tool paths. Include native stitch vias in offline checks.
- Select assembly variants, check DNP exclusions in paste, BOM and CPL outputs, and preserve mechanical holes. Run library updates in the base variant, verify footprint geometry and library revisions, and restore the original variant and layer visibility.
- Set fixed solder mask expansion in a pinned native rules file. Report via mask settings, rule expectations and observed Gerber openings separately.
- Verify CAM against a pinned native board. Compare placed cutouts, mirrored arcs and custom paste windows. Detect repeated machining and separate verified combined drills into plated and non-plated files.
- Compare supplied 3D PCB transforms, bores and slot ends against the saved board offline. Distinguish rounding from offsets, missing geometry and ambiguous measurements.
- Preserve saved 0.8.0 candidates and routing jobs while giving newly generated results distinct identities.

## 0.8.0 (2026-12-29)

- Inspect and edit local EAGLE library footprints, compare dimensioned SVG previews and export a separate validated library.
- Generate passive, SOIC, SOT, QFN, QFP and connector packages with complete device and symbol mappings.
- Require reviewed pin and land-pattern evidence for export, including unused, repeated, NC, DNC and exposed terminals.
- Account for rounded SMD corners in clearance checks and keep saved `0.7.1` candidates readable.

## 0.7.1 (2026-12-28)

- Keep Fusion edits on the intended document and report failed command batches with their readback.
- Remove incomplete native exports in add-in 0.15.2.
- Check board cutouts, copper clearance, trace widths and via drills before accepting a layout.
- Apply routing time limits during connection planning and keep saved `0.7.0` candidates readable.
- Correct KiCad arc imports, Gerber copper checks, JLC placement reports and stackup presets.
- Preserve library records and datasheet evidence across failed or concurrent updates.

## 0.7.0 (2026-12-23)

- Inspect Fusion CAM job layers, drills, offsets and output formats with `inspect_cam_job`.
- Export a verified local ZIP from the active board with `export_gerbers` and add-in 0.15.1.
- Check plated slots against straight Excellon routes and G85 cuts with `check_gerbers`.
- Route related signals together and favor close parallel lanes where nearby copper allows.
- Prefer extra separation around power and sensitive traces. Set `route_group` and `sensitive` in offline policies for custom nets.
- Default routed vias to Auto diameter and select the drill from the trunk width and board rules.
- Give every electrical terminal its own pin in generated symbols, including unused terminals.

## 0.6.0 (2026-12-15)

- Size single traces and differential pairs against a reviewed manufacturer stackup with `match_impedance`.
- Preview and apply new controlled routes with `route_impedance`. Check saved reference copper before writing and verify the routed geometry afterward.
- Inspect local impedance, pair spacing, neck-downs, reference-plane gaps, layer changes, via stubs and nearby return vias with `check_trace_impedance`.
- Bundle add-in 0.15.0 with Fusion 2707 support for command batching, autorouting and named-net rip-up.
- Inspect up to 100 parts and nets from one fresh board and schematic export with `inspect_parts_and_nets`.
- Skip redundant file reference lookups when Fusion identifies one linked editor.
- Finish editor switches early when Fusion confirms the workspace, active document and editor.
- Follow document creation, deactivation, save start, workspace changes and completed uploads with `get_fusion_events` in add-in 0.14.28.
- Track the latest selection change separately so clicks preserve command history.
- Open offline candidates from `0.5.0`, `0.4.0` and `0.3.0+workflow.35` with their original manifest hashes.

## 0.5.0 (2026-12-12)

### Offline layout

- Place eligible passives in pin order near their ICs and stagger crowded rows.
- Snap placements, schematic symbols and net routing to default grids with local exceptions for tight spaces.
- Keep board and net-class rules in force when searching finer routing grids.
- Plan signal paths around power pours, ground coverage and cutouts in the layer stack.
- Size traces using documented loads and preserve existing trunk widths during routing.
- Compare approved smaller passive packages before explicitly selecting a project revision.
- Load earlier `0.4.0` and `0.3.0+workflow.35` candidates with their original manifest hashes.

The CircuitSetup release uses the existing Fusion add-in 0.14.27 and reload helper 0.2.0.

### Routing and verification safeguards

- Bind native autorouting and staged schematic and library scripts to their intended Fusion documents. Add-in 0.14.27 also validates the exact document family before guarded close.
- Validate board-edge clearance for pair and bus routes. Preserve source trunk width during offline repairs, check actual pad layers, and keep component sides consistent with placement previews.
- Include native via stitching in copper checks. Confirm parallel current paths before combining via capacity and report unverified fill or current evidence explicitly.
- Reject ambiguous KiCad net mapping and unsupported pad or via geometry. Verify imported routes and schematic component values against their source.
- Align bundled JLC drill and pad-clearance minimums across classic and native rule files.

## 0.4.0

### Server-only compiler workflow

- Compile hash-pinned EAGLE designs into deterministic schematic, board and review artifacts.
- Save bounded offline routing jobs and promote the reviewed board without rerouting.
- Import one passing candidate through the guarded paired importer and resume by request ID.
- The Fusion add-in remains at 0.14.23.

### Import lifecycle review fixes

- Scope first-save event verification to the import request and read all event pages.
- Permit public completion of a verified, ticket-bound 0.14.22 recovery patch without
  allowing unpatched writes or new imports on that version.
- Revalidate retained `not_started` tickets before rebinding their server journal after reload.
- Keep rejected-import cancellation terminal when a stale finish call is repeated.

### Verified moves with unsupported placement reporting (workflow.33)

- Preserve a verified move/rotation result when optional placement reporting encounters
  unsupported SLOT geometry. Report `placement_status=unverified` and null effect lists;
  do not claim that unknown clearances passed or retry a successful mutation.
- Return the same explicit limitation for dry runs and omit their unsupported picture.
  Pose/side verification, bystander rollback, constrained planners and SLOT guards remain strict.

### Imported family first save (workflow.32 / add-in 0.14.23)

- Verify the unique imported child documents and complete source signatures before
  saving when Fusion exposes no unsaved SDK family links. Require both exact native
  missing-link errors, null child links, never-saved identities and importer termination.
- Bind the first-save document IDs, submit SaveAs once, and require saved identities,
  strict reciprocal links and matching exports/source signatures after saving.
- Reconcile those saved identities even when SaveAs returns false or raises after
  committing; preserve the response diagnostic and never repeat the save.
- Include a pinned native-console completion patch for an already-pending 0.14.22
  ticket; it replaces only the reviewed finish functions without reloading or saving.

### Native Electronics product identity (workflow.31 / add-in 0.14.22)

- Resolve Electronics products through native parent-document identities instead of
  comparing separate SDK product wrappers. Reject ambiguous child matches.
- Verify imported document and reciprocal link exports against the new family before
  saving; retain full source part/sheet/contact and original-document checks.
- Require add-in 0.14.22 for import start/finish; cached status still supports 0.14.21.

### Guarded native file selection (workflow.30; server only)

- Add `select_eagle_pair_import_file` to select only the pending import's pinned
  staged schematic or board through its owned Windows Open picker, with session,
  process, destination, source-hash and native-control checks and one-time receipts.
  Journal original start arguments and require complete still-active importer events
  before filename entry and submission; untracked tickets cannot use this helper.
- Keep selection separate from linked-family read-back/save. Unknown UI states or
  uncertain posts do not trigger repeated clicks. No add-in reload is required.
- Include a default-read-only native recovery script for confirmed rejected imports;
  closure requires empty new documents, unchanged original metadata/links/exports,
  exact source/session binding and an explicit apply manifest.

### Deferred import dispatch (workflow.29 / add-in 0.14.21)

- Dispatch the native importer after replying, using the existing bridge worker
  and UUID job channel instead of a timer/prefixed event. Record handler acknowledgement
  independently of the SDK queue return; a read-only native probe uses the same path.
- Cancel unacknowledged queued jobs before reporting `not_started`. Explicit retries
  reuse that request and its staged copies after rechecking every guard; uncertain
  imports stay blocked. Controlled reloads retain known-not-started tickets.

### Native destination lookup fix (workflow.28 / add-in 0.14.20)

- Check new-product name collisions through supported `DataFiles.count/item`,
  bounded to 1000 files, instead of the unavailable `DataFiles.itemByName`.
- Preserve collision rejection and fail before recording/scheduling an import
  when destination validation fails. Same-request recovery stays unchanged.

### Guarded paired-EAGLE import (workflow.27 / add-in 0.14.19)

- Add start/status/finish operations for pinned local `.sch`/`.brd` pairs using
  Fusion's native paired importer. Existing documents must be saved/unmodified;
  the destination must be an explicit existing active project/folder and a new name.
- Return pending file-selection state rather than claiming import success. Cached
  status remains available while native dialogs are open; dialogs are not dismissed.
- Verify the new reciprocal family and complete physical contact mapping before
  saving only the new product. Uncertain outcomes retain their request identity.

### Slot geometry verification boundaries (workflow.26)
- Retain declared through-hole pad shape, diameter, rotation and slot length in
  the shared XML reader; compare slot parameters before package reuse.
- Report SLOT placement/CAM geometry as unverified and refuse routing/clearance
  checks that would otherwise replace the slot with a circle.
- Reject unsupported slotted/routed Excellon commands instead of treating their
  coordinates as round drill hits. No native slot or CAM extent claim is made.

### Library evidence and conversion guards (workflow.25)
- Compare native library identifiers without case sensitivity while preserving
  reviewed evidence, content hashes, exact MPNs and electrical mapping checks.
- Reject duplicate physical pad names, unsupported SMD paste/mask layer selections,
  apertures, zones and keepouts instead of silently producing incomplete footprints.
- Reject cached parts with duplicate pad names before any native insertion call.

### Native library workflow (workflow.24 / add-in 0.14.18)
- Add `new_library` to create a native Electronics library and optionally save it
  in the active project with verified document and cloud-file identity.
- Return bounded project-listing pages with continuation offsets and direct-open
  file IDs instead of discarding slow listings; use bulk native file snapshots.
- Reject ambiguous name-only opens and preserve the close-before-placement guard.

### Functional schematic blocks (workflow.23)
- Complete local feedback paths and repeated-pin connections with continuous orthogonal wires;
  keep one named signal port per external block net and retain local power/ground symbols.
- Refuse blocked local layouts and verify imported wire geometry against the preview.
- Document functional grouping and signal-port boundaries with published schematic guidance.

### Connected schematic wiring (workflow.22)
- Draw continuous orthogonal nets by default in `connect_pins` and reviewed schematic plans,
  joining existing same-sheet pieces while avoiding symbols, other pins and other nets.
- Keep labeled stubs as an explicit `style="labels"` option for distant block ports and the
  legacy grid importer; verify wire geometry as well as schematic and linked PCB net membership.
- Require functional schematic organization in design guidance: signal flow, local support parts,
  inline series parts, branch components and readable spacing before wiring.

### Manufacturer-backed multilayer stacks (workflow.21)
- Assess when two layers are insufficient and select the lowest adequate manufacturer stack.
- Add `prepare_layer_stack` for validated, document-bound stack presets and per-layer reference
  intent, plus `check_layer_stack` for saved native physical readback and export layer mapping.
- Preserve unrelated rules by importing stack-only presets; explicitly distinguish preparation,
  UI import and verification. Support even layer counts with through vias; refuse layer removal.

### Pour layers and priorities (workflow.20)
- Plan each pour on its configured copper layer with explicit same-layer priorities; document
  equal-rank conflicts, same-net merging and independent layers.
- Reject fractional/non-integer ranks instead of silently truncating; test native/export layer
  mapping on two-, four- and six-layer stacks and preserve other pours across all ranks.

### Datasheet-guided pours (workflow.19)
- Require source-linked pour boundaries and connections relative to actual IC pads, orientation,
  keepouts and ground topology; leave unsupported filled-copper checks explicitly unverified.
- Add `add_pour(thermals=false)` for direct connections and verify live native outlines/settings,
  preserving existing pours instead of accepting an increased polygon count alone.

### Datasheet reference and footprint reuse (workflow.18)
- Make the exact part's datasheet pinout and recommended land pattern authoritative during library creation.
- Reuse compatible standard footprints independently of part-specific symbols/devices; create a new
  footprint only for unique geometry or when no existing footprint meets the datasheet.
- Expose these instructions in workflow discovery and library creation/insertion tool guidance,
  including compatibility checks and cited pinout/land-pattern pages.

### IC library acquisition and live via correction (workflow.17)
- Instruct the host to search local libraries, then online CAD sources and install suitable assets,
  creating missing symbols, footprints and 3D representations only as a fallback.
- Require source provenance, exact pin/package checks and 3D alignment verification; incomplete
  or inaccessible assets remain explicit rather than being treated as approved.
- Fix free-router through-via commands for Fusion's native Bottom=304 dialect: use command
  span 1-64 and verify the exported extent. The TPS62160 live test exposed rejection of 1-304.

### Circuit connection verification (workflow.15 / add-in 0.14.17)
- Verify requested pad connections on the linked PCB after `connect_pins`, including
  calls whose schematic pins are already connected; missing forward annotation is a failure.
- Normalize requested net names to Fusion's uppercase convention before checking or writing.
- Allow native GROUP selections for verified bulk circuit edits.
- Handle repeated ADD library-refresh prompts with checks that existing component
  definitions, schematic connections and PCB placement/routing remain intact.
- Size free-router vias from the board's drill/annular rules, carry those sizes through
  planning and writes, and apply required tenting using Fusion's working group-change path.
- Add a live seven-component LED-driver acceptance test covering exact schematic/PCB
  connectivity, placement previews, moves/rotations, routing completion and ERC/DRC.

### Review fixes (workflow.14 / add-in 0.14.16 / reload helper 0.2.0)
- Bind 3D body IDs to the entity/occurrence inventory; reject old IDs after deletion,
  reordering, replacement or token rotation before making any measurement.
- Bind reloads to a one-use startup ticket and an acknowledged bridge session;
  persist verification and keep historical results separate from current liveness.
- Never verify a legacy or unacknowledged request from an unrelated later restart.

### Selection, command and 3D geometry inspection (workflow.13 / add-in 0.14.15)
- Inspect current native selections and active/searchable command definitions without
  executing commands, dismissing dialogs or changing selection.
- Inventory root-context BRep bodies in the active 3D design or verified linked 3D PCB.
- Check actual overlap volumes and minimum clearances for bounded solid-body pairs;
  report closest points, unsupported geometry and incomplete measurements explicitly.
- Require the inspected document identity; retain read-only behavior and existing 3D
  model-side checks. No auto-generation, synchronization, model repair or save.

### Lifecycle management (workflow.12 / add-in 0.14.14)
- List and inspect native Fusion scripts/add-ins; run reviewed folder hashes or
  stop exact identities on explicit request, with MCP/helper targets protected.
- Record bounded document, command and bridge events with cursor, reset, overflow
  and subscription coverage reporting. Detach handlers on stop.
- Package an independent fixed-target reload helper, retain status records, and
  verify a new authenticated bridge session without resubmitting uncertain runs.
- Install both folders; preserve legacy ULP artifacts across add-in reloads.

### ULP review fixes (workflow.11)
- Require and revalidate explicit existing-sheet selectors for schematic edit
  proposals, so switching the visible sheet cannot redirect a reviewed edit.
- Give each preview a unique hashed ID; a new reviewed preview remains usable
  after an unsuccessful attempt, while the previous plan stays single-use.
- Persist legacy bridge results and generated-file locations before read-back,
  including when export or saved-document identity checks fail.
- Regenerate schema-1 plans after upgrading; add-in 0.14.13 remains compatible.

### Registered ULPs (workflow.10 / add-in 0.14.13)
- Discover locally cached Fusion ULPs and register reviewed, hash-pinned sources.
- Run structured read ULPs or preview edit commands, then apply an authorized plan
  once with stale-state checks and whole-export read-back verification.
- Explicitly requested legacy ULP runs retain before/after snapshots and observed
  diffs without promising a preview or rollback; interactive dialogs remain open.
- Self-contained source requirement, example ULPs and usage contracts are documented
  in [registered ULPs](docs/registered-ulps.md).

## Upstream 0.5.0 (2026-12-10)

Fusion 2707.1.23 support for command batching, `autoroute`, and named-net
`rip_up`. Upgrading: run
`fusion-electronics-mcp install-addin --force`, then stop and run the add-in
in Fusion (add-in 0.15.0).

### Reliability
- Eligible writes on Fusion 2707.1.23 run in one undo step through
  Fusion's new `EcadDrawing.executeCommands` batch API (a preview
  API). A command Fusion rejects fails the write with Fusion's own message,
  and the partial change is undone. Builds without that API fall back to
  `beginDesignChange`, then to undoing until the design matches.
- On Fusion 2707, the autorouter can finish in its dialog after AUTO returns.
  The watcher follows that dialog until it closes or the job times out.
- `undo` after `autoroute` reverts the route and the autorouter settings
  swap together (each AUTO LOAD is an undo step that does not show in the
  board), including after a later run that routed nothing. The swap is
  skipped when TopRouter is already off.
- `rip_up(nets=[...])` works on Fusion 2707.1.23, which ignores
  `RIPUP 'NET'`: it now sends `RIPUP ! ...` naming every other net that has
  copper. The check also fails the write if any other net's traces, vias or
  pours changed, and an unknown net name is refused before anything is sent.

## Upstream 0.4.0 (2026-12-10)

From the WarpKVM boards in October 2026: board checks for annular ring, pour
clearance and solder mask, and USB-C board-to-board connectors (G-Switch
GT-USB-7052 / GT-USB-9818A) added to a shared library. Also: writes work
again on Fusion 2707.1.23 (see Reliability). Upgrading from 0.3.0: run
`fusion-electronics-mcp install-addin --force`, then stop and run the add-in
in Fusion.

### Checks
- `check_annular_ring`: vias and through-hole pads whose copper diameter minus
  drill is under 0.15 mm, scaled up with the drill through the sizes
  0.35/0.20, 0.43/0.25, 0.55/0.30, 0.70/0.35 mm (`min_ring_mm`, `sizes`).
  Copper per layer as Fusion makes it (restring rules, the useDiameter bits;
  inner-layer pads sized by restring alone); radial ring reported too;
  vias in SMD pads are marked.
- `check_pour_clearance`: same-layer pour copper closer to controlled-impedance
  traces (classes matching 50 ohm / USB, USB diff pairs) than
  max(3 x width, 2 x H to the nearest reference plane), with the pour net,
  layer, gap and where. Uses the poured copper from Fusion's working copy (as
  last saved), else estimates from the pour outlines; breakouts at the net's
  own pads and vias are skipped and reported.
- `check_solder_mask`: pads (same part included: BGA balls, QFN pins) whose
  mask openings merge or leave a dam under 0.10 mm (JLC green; 0.13 black or
  white), with the openings grown by the board's stop frame; `stop_frame_mm`
  shows what a smaller frame would fix. Same-net and unconnected pairs are
  counted, not flagged.

### Library
- `search_fusion_libraries`: read-only search of Fusion's Library Manager index
  by names, descriptions, footprints and attributes. Returns exact device and
  library names, technology variants, activation/download status and pagination.
  Includes inactive libraries, flags duplicate names and reports unindexed
  libraries instead of implying complete cloud coverage. No add-in update or
  new environment variable is required.
- `add_library_variant`: add a part's footprint to an EXISTING device set as
  a new package variant on its own symbol (no symbol or device set made).
  Pins map to the symbol by name or an explicit `pin_map`; every symbol pin
  must be connected; exact attributes per technology, `dnp_technology` adds
  `_DNP` with `NC/<value>`. Fusion's automatic empty `PACKAGE` attribute is
  deleted. Verified by re-reading the library.
- `get_library_deviceset`: a device set's gates and pins, and every variant's
  package, connects and technology attributes.
- KiCad footprints: `(drill oval W H)` on a plated pad becomes a Fusion SLOT
  pad (`PAD <d> SLOT`, then `CHANGE SLOTLENGTH`); on an unplated pad it is a
  slot milled on layer 46 (it used to become a round hole the slot's width).
- New packages' `>NAME` / `>VALUE`: 0.8128 mm vector, ratio 8 %, bottom-left,
  `>NAME` above `>VALUE` at the footprint's top-left.
- `attach_3d_model` refuses on Fusion builds that crash in Create 3D Package
  (2706.1.14: heap corruption in the 3D scene setup, from the UI too) unless
  `accept_crash_risk=true`.

### Reliability
- Writes work on Fusion 2707.1.23, which dropped `beginDesignChange` from
  the Electronics API (every write failed with "'Board' object has no
  attribute 'beginDesignChange'"). Without it each command is its own undo
  step, so a failed write and the `undo` tool now undo until the design
  matches its state before the call, never further (add-in 0.14.6). The
  autorouter still times out on 2707.

## 0.3.0 (2026-10-09)

From laying out the PoE Magnetics Test Board (RJ45, magnetics, CM4) in
October 2026. Every write stays verified and one undo step; new write tools
take `design=` and refuse when Fusion's active design is another one.

### Placement
- `render_board(courtyards, silkscreen, pad_numbers)`: courtyards with
  overlaps filled red and touching pairs orange (touching is not a
  violation); module outlines that hold several parts are skipped.
- `check_placement`: courtyard overlaps, pad gaps against the rules,
  silkscreen on a neighbour's pads, series parts off their pad's row, and
  tidiness (off grid, almost aligned, mixed rotation, uneven pitch).
- `move_parts`: a batch of moves and rotations in one undo step, undone as a
  whole if any part lands elsewhere or a neighbour is pushed; `dry_run`
  pictures and a report of what the moves introduce or clear. `move_part` and
  `rotate_part` take `dry_run` and now return that report.
- `place_inline`: series parts in one column (or row) on the rows of the pads
  they connect to.
- `tidy_placement`: grid, rows and even pitch for parts that do not matter
  electrically; pair parts move only as one group, net-class parts,
  decoupling caps, crystals and isolation bridges are only nudged; nothing
  moves for silkscreen; rework gaps never shrink.

### Net classes and design rules
- `list_net_classes`, `set_net_class` (writes a rule file to load; never the
  CLASS command), `assign_net_class` (picks nets on schematic wires).
  Values come from each class's design rules first; warns about rules on all
  copper and width rules wider than the class's pads.
- `get_design_rules` reports teardrops, the pair rule and built-in
  clearances; `edit_design_rules` writes a rule file with changes.
- `jlc_limits`: JLCPCB's published limits, cited and dated.

### Routing and DRC
- `route_pair`: coupled via-pair layer changes, vias in heads, tuning on any
  layer, arcs in the centreline, meander style and settings, JLC same-net
  spacing, clearances DRC enforces (class clearances, margin), squeezes
  explained and `neck_down`, coupled detours to lengthen both traces
  (`add_length_mm`) and `group=` targets.
- DRC before and after every write: the reply lists only new errors
  (`FUSION_MCP_DRC_AFTER_WRITES`, `FUSION_MCP_UNDO_ON_NEW_DRC`); `check_drc`
  summarises and diffs.
- Length groups (`set_length_group`, `check_length_groups`) with paths
  through series parts; `length_tolerances`, a cited table of typical
  tolerances.
- Current: `set_net_current`, `size_for_current` (IPC-2221 per layer from the
  real copper), `check_current`, `current_ratings` and `set_part_rating`
  (sizing capped by the weakest part); `route_trace` / `route_net` size from
  a net's current when no width is given.

### Schematic
- `straighten_labels` and `match_labels` for part labels.
- `review_schematic`: supply symbols on other nets, overbar markup;
  `list_nets` / `get_net` show overbar names readably.

### Reliability
- One server process at a time talks to Fusion (a lock shared by all
  sessions' servers; `FUSION_MCP_LOCK_WAIT_S`).
- Replies say when the running server is older than the code on disk.
- Command numbers are exact to 0.1 um (they kept only 6 significant digits).
- Lengths from `list_nets`, `get_net` and `check_length_match` no longer
  count air wires.

### Parts and copper
- `insert_library_part` reuses a package the library already has when its pads are the same
  (two ICs on the same JLC SOT-23-6, for example), instead of refusing the second part. A
  different footprint under an existing package name is still refused.
- New `delete_copper` tool: deletes chosen vias, trace segments and pours of one net and leaves
  the rest alone. To redraw a pour that has stopped filling properly, delete it and `add_pour` it
  again.
- JLC rule files: every same-signal clearance (the SMD-SMD and SMD-pad rules, same-layer via
  spacing) is at or under the smallest different-signal one (0.1 mm), so Fusion's plausibility
  prompt no longer blocks DRC. `edit_design_rules` lowers them the same way and says so.
  Rebuilding the rule files keeps their layer ids, so a rebuild only changes real values.

### Fixes before release
- Lengths count via barrels (the depth between the layers each via joins), so a pair where one
  side changes layer reports its real skew. `route_pair(group=)` honours the group's `measure`
  and `follow_series` and no longer counts old copper of a re-routed pair; between-pair tuning
  lands on the target instead of overshooting by half the skew.
- Neck-down works after rounded tuning (arcs no longer stop it).
- `set_length_group(preset=)` picks exact names first, so DDR4 and HDMI can be chosen.
- `size_for_current` sizes for the net's full current and warns about parts rated below it;
  only parts in the current path count (not TVS diodes or decoupling caps). Vias are checked
  per layer change, at 0.8 A per via by default (IPC-2221 on a 0.3 mm barrel, 25 um plating).
  PoE Type 4 is sized for 0.96 A.
- `tidy_placement` leaves parts alone when a trace ends anywhere on their pads, keeps P/N pair
  groups together, keeps `place_inline` alignment, skips locked parts, and re-checks after its
  last pass.
- A write is not sent when Fusion did not answer the DRC before it. DRC after writes runs only
  for board writes and puts the schematic editor back. The shared lock stays held until a
  request that timed out has really finished, and multi-step tools hold it throughout.
- Per-design data (length groups, net currents) is saved atomically under the shared lock, in
  a file named by a hash of the design, so similar names no longer share data.
- Fusion's built-in server: a write is never re-run because its own output contained "not
  initialized"; the whole chain of stdout wrappers is repaired.
- `open_design` matches the folder as well as the name of an already-open design.
- `open_design` by name alone tries the folder the design was last found or seen open in before
  the project's top folder (listing a big project's top folder can time out), and when it does
  time out it names the folders it knows. A design last seen in another project is reported as
  such (with the project to make active) instead of searching the active one.
- Only one copy of the add-in runs in a Fusion process (say the installed copy and one added
  from a source folder): a second copy refuses to start and says where the running one is, and
  stopping a copy no longer deletes the running copy's connection file (add-in 0.14.5).
- Hardening: rule files are written only to the rules folder, the temp folder, Downloads or
  Documents; the add-in allows AUTO SAVE / LOAD only for files in the temp folder ;
  previews go to the per-user data folder; the autorouter's temp folder is removed after a run;
  part ratings are saved atomically under the shared lock.


## 0.2.0 (2026-10-04)

First public release.

### Connection
- Talks to Fusion through the bundled add-in (`fusion-electronics-mcp
  install-addin`; 127.0.0.1 only, token-gated). Fusion's built-in MCP server
  is the fallback when the add-in is not running; saving and pushing to the
  3D PCB refuse to run on it, since it drops library saves and cancels
  Fusion's dialogs.
- `fusion-electronics-mcp doctor` checks the setup; `tools` lists the tools.
- Every write is verified by reading the design back and undone on mismatch;
  one undo step per tool call; Fusion's dialogs are answered safely (Windows);
  keyboard focus is handed back if Fusion takes it.

### Schematics drawn as blocks
- `import_netlist_from_kicad` draws a reviewable schematic by default
  (`style="blocks"`): each IC or connector with its passives wired to it
  (series parts inline, caps and pull-ups hanging off the net, LED and FET
  drivers stacked, bootstrap caps bridging their pins), labels only on nets
  that leave a block, ground and rails as power symbols, blocks packed onto
  framed sheets. Parts are added once to read their real symbols, the layout
  is checked offline (every pin, no shorts, no piece of a net joined only by
  name), an HTML preview is written, and every pin is checked against the
  netlist after drawing. `preview_only=true` stops before drawing.
- `pad_map` translates KiCad pad names to library pad names (one-pad parts map
  themselves).

### EasyEDA etiquette across processes
- Every request to EasyEDA goes through one limiter shared by all processes
  on the machine (a clock file in the cache folder plus a lock): at least
  15 s apart with a little jitter, and a 15 minute back-off after a 403 or
  429, so two sessions or a library worker never burst.

### Design rules and stackups
- Rule sets and stackups for every JLCPCB impedance stackup (16 four-layer,
  14 six-layer) and a 2-layer 1.6 mm board, each as a .edru (rules plus
  stackup) and a .estackup. Built by `tools/gen_jlc_stackups.py` from JLC's
  published tables (thicknesses and dielectric constants as JLC states them;
  stacked plies combined in series; a stackup with a material JLC gives no
  dielectric constant for is left out). `list_design_rules` shows them and
  can copy them where Fusion's file dialog reaches. 4- and 6-layer files load
  in Fusion's DRC dialog and Layer Stack Manager (checked). The 2-layer core's Er
  (4.5) is the 2-layer value on JLC's capabilities page.
- Rule values checked against JLC's published capabilities (2026-10-04) and
  raised where they fell short: SMD pad to pad 0.15 mm, hole to hole 0.2 mm,
  PTH annular ring at least 0.18 mm, via ring at least 0.1 mm (via hole to
  track 0.2 mm). Minimum drill is 0.3 mm: JLC drills 0.15 to 0.2 mm but charges
  more for it, so lower it only when a design needs it.

### Opening designs never walks the project
- `open_design` / `open_library` bring an already open document forward
  without listing anything, and otherwise look only in the active project's
  top folder or the one folder you name, stopping after a few seconds.
  Walking a big project's folder tree froze Fusion.

### Your own parts library
- `create_library_part` turns a KiCad footprint (KiCad's own, or JLCPCB's
  exported with easyeda2kicad) into a part in the server's component library,
  with a generated symbol and the JLCPCB number, ready for
  `insert_library_part`. The README walks through setting up a library.

### One symbol style for every two-pin passive
- Parts built into a library (`insert_library_part`) draw resistors,
  capacitors, inductors, ferrites, fuses, crystals, diodes, LEDs and TVS with
  the server's standard symbols, whatever symbol the part came with from
  EasyEDA or KiCad (style inferred from the prefix and description; `"style":
  false` keeps the part's own).

### 3D models that land the right way up
- `attach_3d_model` refuses a model whose body would sit below the board
  (nothing is saved): vendor STEPs are often Y-up, and KiCad's 3D rotation
  signs are the opposite of Fusion's. More of the model below the board than
  above counts as upside down (a flipped through-hole part still pokes its
  pins up). A replacement model's file gets a versioned name.
- `update_from_libraries(refresh_parts=...)` re-pulls parts Fusion's own update
  leaves on an old 3D model (it reports nothing to do), answering Fusion's
  "update device set?" question, and reports every part's 3D model afterwards.
- `push_3d` brings the board into its 3D PCB (creating it the first time and
  answering the Push dialog); `check_3d_models` lists any part whose model is
  on the wrong side, wherever Fusion nests it.
- A question from Fusion that a tool did not expect now fails the call instead
  of quietly getting the safe answer and carrying on.

### Placement and routing, the way a person does it
- `place_clusters`: passives placed around the part they serve by rule (the
  user's patterns; ported from Groundplane's KiCad solver, plus chains and
  connector pins at a board edge escaping into the board). Preview first.
- The routing order is a set of tools: `add_pour` (priority `rank`),
  `ground_vias` (a via beside every ground pad, never under a part, 0.3 mm
  drill), `route_close` (every short hop at once), `lay_bus` (ordered parallel
  lanes along a path, staggered ends so tap vias never collide),
  `route_remaining` (the rest, with rip-up and reroute), plus `route_trace` and
  `route_net` for single connections and nets.
- New router (numpy grid, A* with 45-degree moves): about 10x faster than the
  first version on a two-layer power backplane benchmark, pays to cut other nets' power
  pours (cuts dropped from 109 mm to 2 mm) and to run through connector pin
  fields, taps into a net's existing copper, smooths the grid's jogs, and every
  write is checked for connections and for top/bottom traces meeting without a
  via (Fusion's airwire count can miss that).
- Neck-down: a power trace wider than a fine-pitch pad narrows to the pad's
  width close to it and keeps its full width elsewhere.
- Oblong pads (round-ended SMDs, long through-hole pads) are modelled by
  their real shape, so traces can pass their ends at the real clearance.
- Optional `hug` cost in the router: traces prefer the lane one clearance
  beside existing traces, so long runs form bundles.
- Tested on a second board, a 4-layer carrier with 0.65 mm pitch QFN and
  VSSOP parts and 0.15 mm rules: 84 of 84 connections in about 13 s, no
  clearance errors, 10% shorter than the board's Freerouting routing.
- `import_placement_from_kicad` places each part by where its pads must land
  (`fit_pads`, on by default), so a Fusion footprint whose origin or pin-1
  orientation differs from KiCad's still lands pad for pad; parts whose pads
  still disagree by more than 0.1 mm are reported.
- Fixed: a KiCad bottom-side part at angle R is Fusion's mirrored part at
  180 - R, not R + 180 (the two agree only at 0 and 180; at 90 and 270 the
  old rule swapped the pads). Checked against pcbnew pad positions.
- Block schematics: nets named like supplies (3V3_AUX, +5V, V12) are drawn as
  rails however few pins they have; a decoupling cap joins the block of the
  IC pin it sits next to on the board; output caps follow the regulator that
  makes the rail; a sub-circuit counts each main-part pin it touches once, so
  a buck's output stage stays with the buck, not the connector it feeds;
  spare pins on named nets get a label; a final pass wires any pin left
  unwired and labels any net piece joined only by name.
- Power pours are close to a wall for other nets' traces, and no via is put
  through another net's outer power pour (inner planes still take vias).
- `lay_bus` reports a lane whose taps would land in another net's power pour.
- `remove_stubs` finds dangling ends from the copper itself (Fusion's DRC
  misses a bus lane's tail past its last tap), cuts a tail back to its last
  tap, and undoes any change that adds an unrouted connection.
- Fixed: `route_remaining` could tap copper of the net that was not yet joined
  to the pin it was routing to (a bus lane no pin had reached), leaving the
  connection open while reporting it routed. Taps are now limited to copper
  joined to the goal, and joins part-way along a trace count as joined.
- Block schematics: wire ends are snapped onto pins after a block is moved
  (rounding could leave one 0.0001 mm off, which Fusion does not connect).
- `stitch_vias` keeps off parts and out of other nets' pours.
- `import_routing_from_kicad` copies a KiCad board's tracks and vias.
- Writes containing editor settings (SET) are one undo step again.

### Tools (77)
- Review: board/schematic summaries, parts, nets, DRC, ERC, schematic review
  rules, `render_board`.
- Signal integrity: differential pairs, length matching, impedance estimates
  from the design's stackup.
- Schematic capture: place parts, connect pins with labels, rename nets or a
  single segment, label split nets, new sheets with a frame.
- Placement: move/rotate, KiCad placement and netlist import, placement
  scoring and suggestions.
- Routing: `route_pair` (coupled, exact 45-degree geometry, rounded length
  tuning, pre-checked clearances), traces, vias, fanouts, pours with thermal
  reliefs, via stitching with per-net keep-away, autorouter (works around
  Fusion's hanging TopRouter variant), stub and via cleanup, rip-up.
- Libraries: build parts from JSON (pads and connections verified), 3D models,
  update a design from its libraries; KiCad footprint import keeps pin-1 marks.
- JLCPCB: BOM, CPL with orientation corrections (library attributes or
  derived from JLC's footprints), `check_jlc_orientation`, `check_gerbers`.
