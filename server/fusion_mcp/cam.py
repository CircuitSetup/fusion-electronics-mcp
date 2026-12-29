"""Preflight a Fusion Electronics .cam file and verify native output before publishing it."""

from collections import Counter
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
import zipfile

from fusion_offline import design, gerbers
from fusion_offline.compiler.paths import _local_path, _check_parents, _checked_stat
from .dialogs import FORM_CAM_EXPORT
from .addin.FusionElectronicsMCP.cam_job import validate_local_job


def _signal_layers(selected):
    return [n for n in selected if n <= 16 or 257 <= n <= 304 or
            (57 <= n <= 64 and 17 in selected and 18 in selected)]


def _span(selected):
    return gerbers.copper_id(selected["from"]), gerbers.copper_id(selected["to"])


def inspect(path, root):
    preset = _local_path(Path(path).expanduser())
    if preset.suffix.lower() != ".cam":
        raise ValueError("Specify a Fusion Electronics .cam preset")
    _check_parents(preset)
    _checked_stat(preset)
    data = preset.read_bytes()
    job = json.loads(data)
    validate_local_job(job)
    problems = []
    board = design.parse_board_design(root)
    stack = board.copper_layers
    ids = [gerbers.copper_id(n) for n in stack]
    if (ids[0], ids[-1]) != gerbers.THROUGH or len(ids) != len(set(ids)):
        raise ValueError(f"Unsupported CAM copper stack {stack}")
    holes, counts = gerbers.design_holes(root, include_slots=True, design=board)
    hits = Counter(span for _, span in holes.specs)
    required_drills = set(holes.specs)
    if holes.slots:
        required_drills.add(("PSLOT", gerbers.THROUGH))
    groups = [g for g in job["outputs"] if g["output_type"] in ("gerber", "drill")]
    copper, layers, drills = [], set(), set()
    auto = False
    filenames = set()
    outline = False
    if job.get("units") not in ("metric", "imperial"):
        problems.append("Expected metric or imperial CAM units")
    for group in groups:
        kind = group["output_type"]
        fmt = group.get("format_specifier")
        if not isinstance(fmt, dict) or not all(type(fmt.get(k)) is int and 1 <= fmt[k] <= 7
                                                for k in ("integer", "decimal")):
            problems.append(f"Invalid {kind} coordinate format")
        if kind == "gerber" and group.get("version") not in ("RS274X", "X2"):
            problems.append("Expected RS274X or X2 Gerber format")
        for row in group["outputs"]:
            name = row.get("filename_format")
            if not name:
                problems.append(f"Missing {kind} output filename")
            elif name.casefold() in filenames and not any(t in name for t in ("%FF", "%FROM", "%TO")):
                problems.append(f"Duplicate CAM output filename {name}")
            else:
                filenames.add(name.casefold())
            if row.get("enabled", True) is not True or group.get("enabled", True) is not True:
                problems.append(f"Disabled CAM output {name}")
            opts = row.get("advanced_options", {})
            if not isinstance(opts, dict) or any(opts.get(k, 0) != 0 for k in (
                    "offset_x", "offset_y", "mirror", "rotate", "upside_down")):
                problems.append(f"{name} has an offset or transform outside board coordinates")
            selected = row.get("layers")
            if kind == "drill":
                if row.get("type") == "autodrills":
                    auto = True
                elif (row.get("type") == "excellon" and isinstance(selected, dict)
                      and all(type(selected.get(k)) is int for k in ("from", "to"))
                      and isinstance(row.get("drills"), dict)):
                    span = _span(selected)
                    flags = row["drills"]
                    if not flags or not all(type(value) is bool for value in flags.values()):
                        problems.append(f"Invalid drill settings in {name}")
                    elif (selected["from"] <= 0 or selected["to"] <= 0 or not all(n in ids for n in span)
                          or ids.index(span[0]) >= ids.index(span[1])):
                        problems.append(f"Invalid drill layer span in {name}")
                    else:
                        drills.update((k, span) for k, enabled in flags.items() if enabled)
                else:
                    problems.append(f"Unsupported Excellon settings in {name}")
                continue
            if (row.get("type") != "gerber_layer" or not isinstance(selected, list)
                    or not all(type(n) is int and n > 0 for n in selected)):
                problems.append(f"Invalid Gerber layer selection in {name}")
                continue
            layers.update(selected)
            profile = row.get("board_outline") is True or 20 in selected
            outline |= profile
            signal = _signal_layers(selected)
            roles = sum(bool(set(selected) & group) for group in
                        ({21, 25, 27}, {22, 26, 28}, {29}, {30}, {31}, {32}))
            if roles + profile + bool(signal or {17, 18}.intersection(selected)) > 1:
                problems.append(f"{name} mixes separate fabrication layers")
            if signal:
                copper.extend(signal)
                if len(signal) != 1 or not {17, 18}.issubset(selected):
                    problems.append(f"{name} needs one copper layer plus Pads and Vias")
    if [gerbers.copper_id(n) for n in sorted(copper)] != ids:
        problems.append(f"CAM copper layers {sorted(copper)} do not match board stack {stack}")
    if not outline:
        problems.append("Missing board outline")
    required = {29, 30, 21}
    if gerbers.smd_pads(root, True):
        required.add(31)
    if gerbers.smd_pads(root, False):
        required.add(32)
    if root.find("./drawing/board/plain/text[@layer='22']") is not None:
        required.add(22)
    if missing := required - layers:
        problems.append(f"Missing mask, legend or paste layers {sorted(missing)}")
    spans = {span for _, span in required_drills} or {gerbers.THROUGH}
    flags = {"PTH", "NPTH", "VIA", "PSLOT"} if auto else {kind for kind, _ in drills}
    if not flags.intersection(("PTH", "NPTH", "VIA", "PSLOT")):
        problems.append("Missing Excellon drill output")
    if not auto:
        for kind, span in sorted(required_drills - drills):
            first, last = (stack[ids.index(n)] for n in span)
            problems.append(f"Drill output omits {kind} on layers {first}-{last}")
    return job, {"ok": not problems, "problems": problems, "preset": str(preset.resolve()),
                 "sha256": hashlib.sha256(data).hexdigest(), "units": job.get("units"),
                 "board_copper_layers": stack, "cam_copper_layers": sorted(copper),
                 "required_copper": sorted(gerbers.required_copper(root, stack, holes, counts)),
                 "drill_spans": [{"from": stack[ids.index(a)], "to": stack[ids.index(b)], "holes": hits[a, b]}
                                 for a, b in sorted(spans)],
                 "drill_types": sorted(flags), "plated_slots": len(holes.slots), "outputs": groups,
                 "output_types": [g["output_type"] for g in job["outputs"]]}


def _output_patterns(row, report):
    template = row["filename_format"].split("/")[-1]
    pattern = re.sub(r"%(?:FF|N|PROJECTNAME|TEAMHUBNAME)", ".+", re.escape(template))
    if template.startswith("."):
        pattern = ".*" + pattern
    if row["type"] == "gerber_layer":
        yield pattern, None
        return
    spans = ([_span(row["layers"])] if row["type"] == "excellon" else
             [_span(span) for span in report["drill_spans"]])
    for span in spans:
        result = pattern
        for token, n in zip(("%FROM", "%TO"), span):
            aliases = [str(k) for k in range(1, 305) if gerbers.copper_id(k) == n]
            result = result.replace(token, "0*(?:" + "|".join(aliases) + ")")
        yield result, span


def _verify_zip(data, report):
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            files = gerbers.cam_files(archive)
            if not files or archive.testzip():
                raise ValueError("Empty, unsafe or corrupt CAM ZIP")
            remaining = list(files)
            metric = report["units"] == "metric"
            required = {gerbers.copper_id(n) for n in report["required_copper"]}
            hits = Counter()
            slots = 0
            for group in report["outputs"]:
                fmt = group["format_specifier"]
                digits = f"{fmt['integer']}{fmt['decimal']}"
                for row, (pattern, span) in ((r, p) for r in group["outputs"] for p in _output_patterns(r, report)):
                    template = row["filename_format"].split("/")[-1]
                    member = next((f for f in remaining if re.fullmatch(pattern, Path(f.filename).name, re.I)), None)
                    if member is None:
                        raise ValueError(f"Fusion CAM ZIP is missing preset output {template}")
                    remaining.remove(member)
                    content = archive.read(member).strip()
                    if group["output_type"] == "gerber":
                        units = b"%MOMM*%" if metric else b"%MOIN*%"
                        valid = (units in content and f"X{digits}Y{digits}*%".encode() in content
                                 and content.endswith(b"M02*"))
                        if any(gerbers.copper_id(n) in required for n in _signal_layers(row["layers"])):
                            valid = valid and gerbers.copper_artwork(content.decode("utf-8", errors="replace"))
                    else:
                        units = b"METRIC" if metric else b"INCH"
                        valid = content.startswith(b"M48") and units in content and content.endswith(b"M30")
                        drills = gerbers.read_excellon(StringIO(content.decode("utf-8", errors="replace")), member.filename)
                        hits[span] += len(drills.holes)
                        slots += len(drills.slots)
                        valid = valid and all(not extent or extent == span for _, extent in drills.specs)
                        if drills.slots:
                            valid = valid and span == gerbers.THROUGH and all(s.plated is not False for s in drills.slots)
                    if not valid:
                        raise ValueError(f"Invalid or incomplete CAM output {member.filename}")
            if hits != Counter({_span(s): s["holes"] for s in report["drill_spans"]}) or slots != report["plated_slots"]:
                raise ValueError("Fusion CAM ZIP drill hits or slots do not match the required layer spans")
            return sorted(f.filename for f in files)
    except zipfile.BadZipFile as exc:
        raise ValueError("Fusion did not write a valid CAM ZIP") from exc


def export(session, preset, output, expected_document_id):
    target = _local_path(Path(output).expanduser())
    _check_parents(target)
    if target.suffix.lower() != ".zip" or target.exists() or not target.parent.is_dir():
        raise ValueError("Choose a new .zip filename in an existing folder")
    if not expected_document_id:
        raise ValueError("Provide the active 2D board document_id from get_context")
    with session.bridge.lock.hold("export_gerbers"):
        session.bridge.require_cam_idle()
        context = session.context()
        active = context.get("active_document") or {}
        if context.get("active_editor") != "board" or active.get("document_id") != expected_document_id:
            raise ValueError("Activate the requested 2D board and check its document_id")
        before = session.export("board", expected_document_id=expected_document_id)
        job, report = inspect(preset, design.read_xml(before))
        if not report["ok"]:
            return {"ok": False, "preflight": report}
        result = session.bridge.call("export_gerbers", {"expected_document_id": expected_document_id,
                                                         "job": job}, timeout=180, forms=[FORM_CAM_EXPORT])
        temp = Path(result["path"])
        try:
            if result.get("document_id") != expected_document_id or any(
                    not d.get("expected") for d in result.get("dialogs", ())):
                raise ValueError("Fusion did not confirm CAM export on the intended board")
            data = temp.read_bytes()
        finally:
            temp.unlink(missing_ok=True)
        if before != session.export("board", expected_document_id=expected_document_id):
            raise ValueError("Board changed during CAM export")
    files = _verify_zip(data, report)
    stream = target.open("xb")
    try:
        with stream:
            stream.write(data)
    except OSError:
        target.unlink(missing_ok=True)
        raise
    return {"ok": True, "path": str(target), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "files": files, "preset_sha256": report["sha256"], "board": active}
