"""Preflight a Fusion Electronics .cam file and verify native output before publishing it."""

import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import zipfile

from fusion_offline import design, gerbers
from .dialogs import FORM_CAM_EXPORT
from .addin.FusionElectronicsMCP.cam_job import validate_local_job


def _stack_ids(layers):
    # EAGLE, legacy Fusion and current Fusion number bottom copper 16, 64 and 304.
    bottom = max(layers, default=0)
    return [n - bottom if bottom in (16, 64, 304) and n > bottom // 2 else n for n in layers]


def inspect(path, root):
    preset = Path(path).expanduser()
    if preset.suffix.lower() != ".cam":
        raise ValueError("Specify a Fusion Electronics .cam preset")
    data = preset.read_bytes()
    job = json.loads(data)
    validate_local_job(job)
    problems = []
    stack = design.parse_board_design(root).copper_layers
    holes, counts = gerbers.design_holes(root, include_slots=True)
    groups = [g for g in job["outputs"] if g["output_type"] in ("gerber", "drill")]
    copper, layers, drills = [], set(), set()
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
            elif name.casefold() in filenames and "%FF" not in name:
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
                    drills.update(("PTH", "NPTH", "VIA", "PSLOT"))
                elif (row.get("type") == "excellon" and isinstance(selected, dict)
                      and all(type(selected.get(k)) is int for k in ("from", "to"))
                      and isinstance(row.get("drills"), dict)):
                    span = _stack_ids([selected["from"], selected["to"]])
                    flags = row["drills"]
                    if not flags or not all(type(value) is bool for value in flags.values()):
                        problems.append(f"Invalid drill settings in {name}")
                    elif span == [1, 0]:
                        drills.update(k for k, enabled in flags.items() if enabled)
                    elif (selected["from"] >= selected["to"] or
                          not all(n in _stack_ids(stack) for n in span)):
                        problems.append(f"Invalid drill layer span in {name}")
                else:
                    problems.append(f"Unsupported Excellon settings in {name}")
                continue
            if (row.get("type") != "gerber_layer" or not isinstance(selected, list)
                    or not all(type(n) is int and n > 0 for n in selected)):
                problems.append(f"Invalid Gerber layer selection in {name}")
                continue
            layers.update(selected)
            outline |= row.get("board_outline") is True or 20 in selected
            signal = [n for n in selected if n <= 16 or 257 <= n <= 304 or
                      (57 <= n <= 64 and 17 in selected and 18 in selected)]
            if signal:
                copper.extend(signal)
                if len(signal) != 1 or not {17, 18}.issubset(selected):
                    problems.append(f"{name} needs one copper layer plus Pads and Vias")
    if _stack_ids(sorted(copper)) != _stack_ids(stack):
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
    if not drills.intersection(("PTH", "NPTH", "VIA", "PSLOT")):
        problems.append("Missing through-board Excellon drill output")
    for count, flag in ((counts["tht_pads"] - len(holes.slots), "PTH"), (counts["holes"], "NPTH"),
                        (counts["vias"], "VIA"), (len(holes.slots), "PSLOT")):
        if count and flag not in drills:
            problems.append(f"Drill output omits {flag} ({count} in board)")
    return job, {"ok": not problems, "problems": problems, "preset": str(preset.resolve()),
                 "sha256": hashlib.sha256(data).hexdigest(), "units": job.get("units"),
                 "board_copper_layers": stack, "cam_copper_layers": sorted(copper),
                 "drill_types": sorted(drills), "plated_slots": len(holes.slots), "outputs": groups,
                 "output_types": [g["output_type"] for g in job["outputs"]]}


def _verify_zip(data, report):
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            files = [f for f in archive.infolist() if not f.is_dir()]
            if (not files or len({f.filename.casefold() for f in files}) != len(files)
                    or any(f.filename.startswith("/") or "\\" in f.filename or ":" in f.filename
                           or ".." in f.filename.split("/") for f in files) or archive.testzip()):
                raise ValueError("Empty, unsafe or corrupt CAM ZIP")
            remaining = list(files)
            metric = report["units"] == "metric"
            for group in report["outputs"]:
                fmt = group["format_specifier"]
                digits = f"{fmt['integer']}{fmt['decimal']}"
                for row in group["outputs"]:
                    template = row["filename_format"].split("/")[-1]
                    pattern = re.sub(r"%(?:FROM|TO)", r"[0-9]+", re.escape(template))
                    pattern = re.sub(r"%(?:FF|N|PROJECTNAME|TEAMHUBNAME)", ".+", pattern)
                    if template.startswith("."):
                        pattern = ".*" + pattern
                    member = next((f for f in remaining if re.fullmatch(pattern, Path(f.filename).name, re.I)), None)
                    if member is None:
                        raise ValueError(f"Fusion CAM ZIP is missing preset output {template}")
                    remaining.remove(member)
                    content = archive.read(member).strip()
                    if group["output_type"] == "gerber":
                        units = b"%MOMM*%" if metric else b"%MOIN*%"
                        valid = (units in content and f"X{digits}Y{digits}*%".encode() in content
                                 and content.endswith(b"M02*"))
                    else:
                        units = b"METRIC" if metric else b"INCH"
                        valid = content.startswith(b"M48") and units in content and content.endswith(b"M30")
                    if not valid:
                        raise ValueError(f"Invalid or incomplete CAM output {member.filename}")
            return sorted(f.filename for f in files)
    except zipfile.BadZipFile as exc:
        raise ValueError("Fusion did not write a valid CAM ZIP") from exc


def export(session, preset, output, expected_document_id):
    target = Path(output).expanduser().absolute()
    if target.suffix.lower() != ".zip" or target.exists() or not target.parent.is_dir():
        raise ValueError("Choose a new .zip filename in an existing folder")
    if not expected_document_id:
        raise ValueError("Provide the active 2D board document_id from get_context")
    with session.bridge.lock.hold("export_gerbers"):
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
