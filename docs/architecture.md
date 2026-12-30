# Architecture and Fusion behaviour

How the server talks to Fusion, and the Fusion Electronics behaviours every
tool is built around. Verified on Fusion 2705.1.15 (Windows, embedded Python
3.14) unless noted. The guarded variant workflow, silent-check fallback,
refill sampling, native-snapshot CAM verification, profile arcs, plating
separation and supplied 3D inspection comparison have offline tests only.

## Pieces

```
MCP client  <-stdio->  MCP server (this package, outside Fusion)
                          |  TCP 127.0.0.1, random port + token (bridge.json)
                          v
                       Fusion add-in (FusionElectronicsMCP)  -- fixed operations only
                          |  CustomEvent -> Fusion's main thread
                          v
                       adsk.electron API, exportManager, Electron.run / Electron.runScript
```

- **The add-in is thin and fixed.** It exposes named operations (export, run
  commands, save, open/close documents, a few API reads). It never executes
  code sent to it, and `run` refuses EAGLE verbs outside an allow list.
- **Reads** come from Fusion's official EAGLE XML export (`exportManager`),
  parsed offline (`fusion_offline`). One export is a complete, consistent
  snapshot of the board or schematic in about a second.
- **Writes and undo.** Fusion 2707.1.23 runs eligible EAGLE commands as one
  `EcadDrawing.executeCommands` batch. The preview API stops on a failed
  command and returns its error. The server verifies the export and rolls
  back partial changes on the intended document. The text command path uses
  `beginDesignChange` / `endDesignChange` when available. Without grouping,
  the server uses a bounded number of undo steps and checks the export
  after each one. Editor settings, history and inspection commands use the
  text path.
- **Autorouting.** The watcher follows the Routing Variants dialog after
  Fusion acknowledges AUTO. If the outcome is uncertain, the server stops
  before readback or settings restoration. `undo` checks the original
  autorouter settings as well as the board because AUTO LOAD adds a step
  invisible in the board export.
- **Offline package** (`fusion_offline`, stdlib only): parsers, JLC BOM/CPL,
  SI estimates, the schematic review rules, routing geometry (pairs, stitching,
  placement scoring), gerber checks, JLC orientation. Testable without Fusion.

## Network

127.0.0.1 only, except `check_jlc_orientation(fetch=true)`, which downloads
footprints from easyeda.com (see `server/fusion_mcp/easyeda.py`: cached
forever, at least 15 s between requests, back-off after a 403, an honest user
agent). The service tools (`request_design_review`, `get_assembly_quote`) are
stubs that make no network calls.

## Dialogs

Fusion reports errors and asks questions with modal dialogs and notification
toasts, which block automation. The server runs a watchdog during every call
(Windows UI Automation through PowerShell, `dialogs.py`):

- message boxes get a safe answer (Cancel / No / Close / OK, never Yes) unless
  the calling tool registered an expected (pattern, button) pair;
- forms (e.g. the "Name" form when renaming a multi-segment net) are answered
  by registered actions, otherwise cancelled;
- toasts are read and returned as `Fusion said: ...` (they are Fusion's only
  error channel for commands).

While a call runs, keyboard focus is handed back to the window the person was
using if Fusion grabs it (`FUSION_MCP_KEEP_FOCUS=0` turns this off).
Mac: the dialog watchdog and focus guard are Windows-only so far; tools work,
but a dialog on a Mac needs a person to close it.

## Fusion behaviours the tools depend on

Commands and coordinates
- Quote names: `ROTATE R90 R1` reads `R1` as a 1-degree angle.
- MIRROR, PACKAGE, NAME (and pick-based DELETE / CHANGE) only work at a
  coordinate; EAGLE picks the nearest visible object, so pick-based edits show
  only the target layer first and restore the visible layers after.
- Every write is wrapped in `GRID MM 0.0001; ... GRID LAST;`: MOVE snaps relative
  to the part's off-grid position, and a bare `GRID MM` changes the person's grid.
- `WIRE` uses the current bend style even between explicit points: a segment
  that is not exactly 0/45/90 degrees is split into a micro-jog (polygons too).
  Routing geometry is therefore made exactly octilinear before it is written.
- A wire end connects to a pad only at the pad origin; a few microns off leaves
  an air wire.
- Multi-pad `CONNECT` must be one line per pin (`CONNECT 'G$1.A' '1 3'`); a
  second CONNECT for the same pin replaces the first.
- In the library editor, `MOVE` through `Electron.run` silently did nothing;
  the same commands through `Electron.runScript` work.

Layers and rules
- Copper layer numbers: 2-layer Top 1 / Bottom 304; 4-layer 1, 2, 303, 304.
  Layer 16 is an unused inner "Route16", not the bottom. The classic export
  renumbers to 1, 2, 15, 16.
- Pad copper = max(library diameter, drill + 2 x clamp(rv x drill, rlMin, rlMax))
  from the design rules; via copper likewise.
- Design rules (V2) live in the design; the working copy refreshes only after a
  save. The API cannot write them: people load `.edru` files in the DRC dialog.
- Net classes (2705.1.25): a class lives in the board's `<classes>` (number,
  name, width, drill, class-to-class clearance) and in the V2 rules as a
  "Minimum Copper Width", "Minimum Drill Size" and "Copper Clearance" rule with
  `onescope="classes=N"` (clearance also `otherscope="classes=N"`), ahead of
  the built-in rules. The legacy width fills in only after a save. The
  `CLASS` command made rules that hit all copper and survived UNDO, so
  classes are made by loading a generated `.edru` (or the Net Classes dialog);
  nets are put in a class with `CHANGE CLASS name (x y)` on a schematic wire
  (`CHANGE CLASS name net` fails). A class width rule also covers the class's
  pads.
- Loading an `.edru` replaces all rules; the working copy the server reads
  them from is the last saved state, so rule files are built only from a
  saved design.
- `SET POLYGON_RATSNEST ON` is needed for pours to fill; `CHANGE THERMALWIDTH`
  sets relief spokes (Fusion's default 0.1524 mm is thin).
- Never wrap AUTO / DRC / ERC / RATSNEST / SET in a design change: wrapping AUTO
  broke undo for the whole session.

Sessions and safety
- Each Claude session runs its own server; an OS file lock in the per-user data
  folder lets one at a time talk to Fusion, held for a write's whole export,
  write, read-back and undo.
- Writes take `design=` and check Fusion's active design just before writing:
  another session (or the person) can switch designs between calls, and part
  names like R1 exist on most boards.
- Command numbers are written to 0.1 um (`:g` kept 6 significant digits, so
  coordinates over 100 mm were rounded).

Autorouter (AUTO)
- Opens a "Routing Variants" dialog and starts variants at once. End Job applies
  the variant loaded in the board, not the highlighted row: invoke the chosen row.
- The TopRouter variant can hang at the share already routed; the tool runs the
  job with it off (control file `TopRouterVariant = 0`) and restores the design's
  settings afterwards.
- It asks whether to run when a layer with objects (an inner plane) is not
  enabled for routing; answering Yes keeps signals off the plane.

Libraries
- Fusion upper-cases library object names.
- Placing a part from a library saved moments earlier in the same session
  crashed Fusion: save, close the library, then place.
- `Electron::UpdateDesignFromAllLibraries` can return without refreshing a pad.
  [Autodesk's VARIANT reference](https://help.autodesk.com/cloudhelp/ENU/Fusion-ECAD/files/ECD-CLI-V.htm)
  describes the default-variant requirement for UPDATE and REPLACE.
  The server verifies the selection in the linked schematic, then compares
  observed pad and hole geometry with the reviewed library. The bridge allows
  only one restricted VARIANT command on a pinned schematic per request.
- 3D packages: `Electron.Create3DPackage <footprint xml>`, import the STEP, save
  the Package3D document through the API before Finish (`Package3DStop`).

Manufacturing
- `Electron.mfgexport` can report success without writing files. The fixed
  `export_gerbers` operation uses Fusion's [MANUFACTURING EXPORT command](https://forums.autodesk.com/t5/fusion-electronics-forum/automatic-cam-export-in-fusion360/m-p/12051280)
  with a temporary copy of the inspected job and a fresh local ZIP path.
  General command and script tools still reject MANUFACTURING. The server
  checks board identity and unchanged XML, ZIP integrity and expected output
  files before creating the requested file. With a pinned native board, it
  also checks [DataFile.dateModified](https://autodeskfusion360.github.io/FusionAPIReference/Fusion_API_Documentation/files/DataFile_dateModified.htm),
  revision and common board geometry, then runs the Gerber and drill comparison
  on the temporary ZIP. Without a pin, call `check_gerbers` separately.
  On Windows with Fusion 2706.1.17, the command opens
  CAM Export File List. The watchdog only confirms the expected local job
  when Upload to Fusion is off. It never selects Update Active CAM Job.
- Native SLOT pads specify the finished length. Subtract the drill width to
  get tool travel, then rotate the endpoints with the pad and transform them
  with the component. Compare each cut once, in either direction. Fusion can
  emit a center coordinate immediately after G00/M15/G01/M16. G85 also
  encodes a straight slot. Other routed shapes remain unverified.
- Gerber profiles support straight strokes and G75 multi-quadrant G02/G03
  arcs with signed centre offsets. The checker samples arcs to 0.001 mm
  sagitta and transforms local footprint contours before matching. Open or
  branched contours and unsupported arc modes leave the check unverified.
  The exterior retains the 0.3 mm tolerance. Cutouts use 0.01 mm.
- The offline splitter requires a unique combined Excellon program. It reads
  both emitted programs back and rejects any coordinate or tool change,
  including a modal coordinate whose meaning changed after partitioning.
- Fusion strokes rounded SMD pads in paste/mask instead of flashing them, so
  paste is checked pad by pad, not by flash count.
- JLC places parts with its EasyEDA footprint; the CPL needs `JLC-ROTATION` /
  `JLC-X-OFFSET` / `JLC-Y-OFFSET` where the library footprint differs. Library
  attributes win over automatic derivation.

## Tests

- `tests/test_offline.py`, `tests/test_server.py`: unit tests, no Fusion needed.
- `tests/live/`: scripts that drive a running Fusion (end-to-end board build,
  dialog catalogue, validation over the designs in the active project). Their
  outputs stay outside the repository.
