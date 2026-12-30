"""Deterministic review files for a saved compiler candidate."""
from collections import defaultdict
from html import escape
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET

from ..design import parse_board_design, parse_schematic_design, transform
from ..sch_layout import Drawing
from ..sch_render import render_svg
from ..symbols import Geo, symbol_pins, symbol_prims
from .canonical import canonical_json_bytes
from .manifest import MANIFEST_FILENAME, _artifact_filename, load_candidate_manifest
from .paths import _check_parents, _local_path


def _schematic_sheets(schematic_xml):
    root = ET.fromstring(schematic_xml)
    schematic = parse_schematic_design(root)
    document = root.find("./drawing/schematic")
    libraries = {lib.attrib["name"]: lib for lib in document.findall("./libraries/library")}
    units = defaultdict(list)
    geometry = {}
    for instance in schematic.instances:
        units[instance.sheet].append(instance)
    pin_nets = {(p.part, p.gate, p.pin): name for name, net in schematic.nets.items() for p in net.pins}
    pin_index = defaultdict(dict)
    for pin in schematic.pins:
        key = pin.part, pin.gate
        pin_index[key][pin.pin] = pin_nets.get((*key, pin.pin), ""), pin.pad or ""
    for number, sheet in enumerate(document.findall("./sheets/sheet"), 1):
        identities = {}
        drawing, symbols, values = Drawing(), {}, {}
        for unit in sorted(units[number], key=lambda row: (row.part, row.gate)):
            part = schematic.parts[unit.part]
            key = (part.library, part.deviceset, unit.gate)
            if key not in geometry:
                lib = libraries[part.library]
                device = next(n for n in lib.findall("./devicesets/deviceset") if n.get("name") == part.deviceset)
                gate = next(n for n in device.findall("./gates/gate") if n.get("name") == unit.gate)
                symbol = next(n for n in lib.findall("./symbols/symbol") if n.get("name") == gate.get("symbol"))
                geometry[key] = Geo(symbol.attrib["name"], symbol_pins(symbol), {}, symbol_prims(symbol))
            symbol = geometry[key]
            ref = f"{unit.part}.{unit.gate}"
            identities[ref] = unit.part, unit.gate, pin_index[unit.part, unit.gate]
            position = unit.x, unit.y, unit.angle, unit.mirror
            drawing.parts[ref] = position
            symbols[ref], values[ref] = symbol, part.value
            x0, y0, x1, y1 = symbol.body()
            xs, ys = zip(*(transform(x, y, *position) for x in (x0, x1) for y in (y0, y1)))
            drawing.boxes.append((min(xs), min(ys), max(xs), max(ys), ref))
        for net in sorted(sheet.findall("./nets/net"), key=lambda node: node.attrib["name"]):
            name = net.attrib["name"]
            for wire in net.iter("wire"):
                drawing.wires.append((name, [tuple(float(wire.attrib[key]) for key in pair)
                                             for pair in (("x1", "y1"), ("x2", "y2"))]))
            for label in net.iter("label"):
                drawing.labels.append((name, float(label.attrib["x"]), float(label.attrib["y"]), 1))
        junctions = sorted({(float(node.attrib["x"]), float(node.attrib["y"]))
                            for node in sheet.findall("./nets/net/segment/junction")})
        description = sheet.findtext("description") or ""
        title = f"Sheet {number}" + (f" · {description}" if description else "")
        svg = render_svg(drawing, symbols, values, {}, title=title, junctions=junctions, identities=identities)
        yield f"schematic_sheet_{number}", title, (svg + "\n").encode()


def _layer_violations(board, policy):
    stack = set(parse_board_design(board).copper_layers)
    violations = []
    for signal in board.findall("./drawing/board/signals/signal"):
        net = signal.attrib["name"]
        net_policy = policy["policies"].get(net, {})
        allowed = set(net_policy.get("allowed_layers", stack))
        through = min(stack), max(stack)
        spans = net_policy.get("via_spans", [through])
        if allowed - stack:
            violations.append({"net": net, "geometry": "policy", "layers": sorted(allowed - stack)})
        for node in [*signal, *signal.findall("viastitch/template/via")]:
            if node.tag in ("wire", "polygon") and node.attrib["layer"] != "19":
                disallowed = {int(node.attrib["layer"])} - (allowed & stack)
            elif node.tag == "via":
                first, last = map(int, node.attrib["extent"].split("-"))
                disallowed = set()
                if (first, last) != through or (first, last) not in map(tuple, spans):
                    disallowed = {layer for layer in stack if first <= layer <= last} | {first, last}
            else:
                continue
            if disallowed:
                violations.append({"net": net, "geometry": node.tag, "layers": sorted(disallowed)})
    return sorted(violations, key=lambda row: (row["net"], row["geometry"], row["layers"]))


def review_status(report, diagnostics=None, *, eligible=None):
    """Report the saved connectivity separately from required validation and search outcome."""
    states = {item["check"]: item["status"] for item in report["findings"]}
    pending = sum(row["unjoined_contact_pairs"] for row in report["planes"].values()
                  if row["status"] == "unverified")
    count = report["airwires"]
    if diagnostics == {}:
        routing = "skipped"
    elif states.get("routing_geometry") == "unverified" or states.get("contacts") != "pass":
        routing = "unverified"
    elif count > pending:
        routing = "incomplete"
    elif pending or states.get("full_routing") == "unverified":
        routing = "unverified"
    else:
        routing = "complete"
    return {
        "validation": report["status"], "routing": routing, "open_connections": count,
        "awaiting_fill": pending, "attempted": len(diagnostics or {}),
        "import_eligible": report["status"] == "pass" if eligible is None else eligible,
        **{name: states.get(name, "unverified") for name in (
            "placements", "routing_geometry", "plane_connectivity", "native_erc", "native_drc",
            "datasheets", "manufacturing_review")},
    }


def candidate_status(candidate):
    from .validate import revalidate_candidate

    report, _, _ = revalidate_candidate(candidate)
    return review_status(report,
                         json.loads(candidate.read_artifact("routing_diagnostics"))
                         if candidate.data["routing_job"] else None,
                         eligible=candidate.data["status"] == report["status"] == "pass")


def review_model(title, board, schematic, report, *, request=None, diagnostics=None,
                 eligible=None, sheets=None, policy=None):
    """All geometry comes from the checked XML, never from user-supplied HTML or SVG."""
    from ..eagle import parse_board
    from .board_svg import render_board_svg
    from .routing_job import nearest_contact_tree

    design = parse_board_design(ET.fromstring(board))
    layers = design.copper_layers
    centers = {}
    board_svg = render_board_svg(board, policy or {"protected_nets": []}, request or {}, diagnostics or {},
                                 pad_centers=centers)
    nets = []
    for name, signal in sorted(design.signals.items()):
        wires = [wire for wire in signal.wires if wire.layer in layers]
        groups = report["contact_components"].get(name, [])
        links = []
        if all(tuple(contact) in centers for group in groups for contact in group):
            for a, b in nearest_contact_tree(groups, centers):
                links.append({"a": centers[a], "b": centers[b], "pads": [".".join(a), ".".join(b)]})
        nets.append({
            "name": name, "pads": [".".join(p) for p in signal.contacts],
            "length": round(sum(w.length for w in wires), 4), "widths": sorted({w.width for w in wires}),
            "vias": sum(1 for _ in signal.physical_vias(design.copper_layers)),
            "open": report["airwires_by_net"].get(name), "links": links,
            "plane": report["planes"].get(name, {}).get("status"),
        })
    findings = [dict(row) for row in report["findings"]]
    for connection in (request or {}).get("connections", []):
        detail = (diagnostics or {}).get(connection["id"], {})
        if detail.get("termination") != "routed":
            findings.append({"check": connection["net"], "net": connection["net"], "status": "fail",
                             "detail": connection["label"] + " · " + detail.get("termination", "unresolved"),
                             "x_mm": connection["start"][0], "y_mm": connection["start"][1]})
    if sheets is None:
        sheets = list(_schematic_sheets(schematic))
    by_sheet = defaultdict(list)
    for pin in parse_schematic_design(ET.fromstring(schematic)).pins:
        by_sheet[pin.sheet].extend(f"{pin.part}.{pad}" for pad in (pin.pad or "").split())
    sheet_index = []
    for (_, label, svg), sheet in zip(sheets, ET.fromstring(schematic).findall("./drawing/schematic/sheets/sheet")):
        sheet_index.append({"name": label, "svg": svg.decode(), "pads": by_sheet[len(sheet_index) + 1],
                            "refs": [i.get("part") for i in sheet.findall("./instances/instance")],
                            "nets": [n.get("name") for n in sheet.findall("./nets/net")]})
    return {
        "title": title, "status": review_status(report, diagnostics, eligible=eligible),
        "layers": [{"id": layer, "name": design.layers.get(layer, str(layer))} for layer in layers],
        "size": parse_board(board).size_mm, "parts": len(design.element_names), "nets": nets,
        "findings": findings, "board": board_svg.decode(),
        "sheets": sheet_index,
    }


def review_page(model, *, before=None, changes=None, summary=None, links=()):
    from importlib.resources import files

    template = files(__package__).joinpath("viewer.html").read_text(encoding="utf-8")
    data = {"current": model, "before": before, "changes": changes, "summary": summary}
    # The embedded document is usable via file://. HTML parsing must never see design text
    # as an end tag. The browser parses only the two SVG renderers' XML as geometry.
    payload = json.dumps(data, ensure_ascii=True, sort_keys=True, allow_nan=False,
                         separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
    sources = " ".join(f'<a href="{escape(name)}">{escape(name)}</a>' for name in links)
    sheets = " · ".join(escape(s["name"]) for s in model["sheets"])
    return (template.replace("<!--SOURCES-->", sources).replace("<!--SHEETS-->", sheets)
            .replace("<!--MODEL-->", payload)).encode()


def review_artifacts(candidate_id, inputs, schematic, board, intent, report, artifacts):
    """Build review bytes using the same pinned routing inputs as the candidate."""
    routing = intent["routing"]
    request = json.loads(artifacts.get("routing_request", b"{}"))
    routes = json.loads(artifacts.get("routing_routes", b"{}"))
    diagnostics = json.loads(artifacts["routing_diagnostics"])
    root = ET.fromstring(board)
    design = parse_board_design(root)
    sheets = list(_schematic_sheets(schematic))
    summary = {
        "candidate_id": candidate_id,
        "inputs": inputs,
        "compile_status": "complete",
        "validation_status": report["status"],
        "import_eligible": report["status"] == "pass",
        "routing_counts": {
            "routed": len(routes.get("routes", {})),
            "failed": len(routes.get("failed", {})),
            "unrouted": report["airwires"],
        },
        "routing_budget_consumed": {
            "attempts": sum(row["attempts"] for row in diagnostics.values()),
            "expanded_nodes": sum(row["expanded_nodes"] for row in diagnostics.values()),
            "ripups": routes.get("rips", 0),
            "vias_used": sum(row["vias_used"] or 0 for row in diagnostics.values()),
        },
        "vias_by_net": {name: count for name, signal in sorted(design.signals.items())
                        if (count := sum(1 for _ in signal.physical_vias(design.copper_layers)))},
        "allowed_layer_violations": _layer_violations(root, routing),
        "required_unverified_findings": [row for row in report["findings"]
                                         if row["required"] and row["status"] == "unverified"],
    }
    model = review_model("Candidate review", board, schematic, report, sheets=sheets, policy=routing,
                         request=request, diagnostics=diagnostics if request else None)
    summary["review"] = model["status"]
    links = [MANIFEST_FILENAME, *(_artifact_filename(name) for name in sorted(artifacts)), "candidate-summary.json"]
    return {
        "preview": review_page(model, summary=summary, links=links),
        "summary": canonical_json_bytes(summary),
        **{key: data for key, _, data in sheets},
    }


def render_candidate(manifest_path, expected_sha256):
    """Read the published review and verify all artifact pins without rerendering."""
    return load_candidate_manifest(manifest_path, expected_sha256)


def render_candidate_png(manifest_path, expected_sha256, output_path):
    """Write an optional PNG beside other local output, outside the pinned candidate."""
    from ..render import render

    candidate = render_candidate(manifest_path, expected_sha256)
    target = _local_path(output_path)
    if target.suffix.lower() != ".png" or target.is_relative_to(candidate.path.parent):
        raise ValueError("PNG output must be outside the candidate directory and end in .png")
    _check_parents(target)
    if target.exists():
        raise FileExistsError(target)
    with TemporaryDirectory(dir=target.parent) as directory:
        preview = Path(directory) / "board.png"
        render(ET.fromstring(candidate.read_artifact("board")), str(preview), title="Candidate board")
        _check_parents(target)
        os.link(preview, target)
    return target
