"""Compare the populated board and the fabrication geometry shared by both XML dialects."""
import xml.etree.ElementTree as ET

from . import design, eagle, footprints, gerbers


def package_geometry(package):
    """Include mechanical holes and explicit paste/mask artwork as well as electrical lands."""
    shapes = []
    for node in package:
        if node.tag in ("pad", "smd", "hole"):
            x, y = float(node.attrib["x"]), float(node.attrib["y"])
            if node.tag == "hole":
                shapes.append(("hole", x, y, float(node.attrib["drill"])))
                continue
            name = node.attrib["name"]
            stop = node.get("stop") != "no" and node.get("solderMask") != "off"
            if node.tag == "pad":
                pad = eagle.Pad.from_xml(node)
                pad.require_supported_geometry(package.get("name"))
                shapes.append(("pad", name, x, y, pad.shape, pad.drill, pad.diameter, pad.slot_length,
                               pad.rot % (180 if pad.shape == "slot" else 360), stop))
            else:
                shapes.append(("smd", name, x, y, float(node.attrib["dx"]), float(node.attrib["dy"]),
                               gerbers.copper_id(int(node.attrib["layer"])), eagle.parse_rot(node.get("rot")),
                               float(node.get("roundness", "0")), stop,
                               node.get("cream") != "no" and node.get("solderPaste") != "off"))
        elif node.get("layer") in ("31", "32") and node.tag in ("polygon", "polygonshape"):
            shapes.append(("paste_polygon", node.get("layer"), gerbers.paste_polygon(node)))
        elif node.get("layer") in ("20", "29", "30", "31", "32", "46"):
            shapes.append((node.tag, ET.canonicalize(ET.tostring(node, encoding="unicode"), strip_text=True)))
    return sorted(shapes)


def elements(root):
    board = root.find("./drawing/board")
    packages = footprints.packages(board)
    if len(packages) != len(board.findall("libraries/library/packages/package")):
        raise ValueError("Ambiguous library/package identity on board")
    result = {}
    for el in board.findall("elements/element"):
        ref = el.attrib["name"]
        key = el.attrib["library"], el.attrib["package"]
        if ref in result or key not in packages:
            raise ValueError(f"Ambiguous board footprint for {ref}")
        result[ref] = (key, float(el.attrib["x"]), float(el.attrib["y"]), eagle.parse_rot(el.get("rot")),
                       package_geometry(packages[key]))
    return result


def _pours(signal):
    # Compare the source boundary only. Native fill details are transient after export.
    for pour in signal:
        if pour.tag not in ("polygon", "polygonpour", "polygonshape"):
            continue
        vertices = (pour.findall("vertex") or pour.findall("polygonoutlineobjects/vertex")
                    or pour.findall("polygonshape/polygonoutlineobjects/vertex"))
        if len(vertices) < 3:
            raise ValueError(f"Unverified copper boundary on {signal.get('name')}")
        points = tuple((float(v.attrib["x"]), float(v.attrib["y"]), float(v.get("curve", "0"))) for v in vertices)
        yield gerbers.copper_id(int(pour.attrib["layer"])), pour.get("pour", "solid"), points


def routing(root, *, include_stitches=True, same_format=True):
    """Compare placements separately. Legacy CAM exports can omit generated stitch positions."""
    model = design.parse_board_design(root)
    stack = model.copper_layers
    signals = {}
    for signal in root.findall("./drawing/board/signals/signal"):
        name = signal.attrib["name"]
        sig = model.signals[name]
        wires = sorted((w.x1, w.y1, w.x2, w.y2, w.width, w.curve, gerbers.copper_id(w.layer))
                       for w in sig.wires if w.layer != 19)
        vias = sorted((v.x, v.y, v.drill, v.diameter, v.shape,
                       (v.always_stop, v.solder_mask or "") if same_format else (),
                       tuple(map(gerbers.copper_id, design.via_span(stack, v.extent))))
                      for v in (sig.physical_vias(stack) if include_stitches else sig.vias))
        signals[name] = sorted(sig.contacts), wires, vias, sorted(_pours(signal))
    if len(signals) != len(root.findall("./drawing/board/signals/signal")):
        raise ValueError("Duplicate board signal names")
    holes = sorted((float(h.attrib["x"]), float(h.attrib["y"]), float(h.attrib["drill"]))
                   for h in root.findall("./drawing/board/plain/hole"))
    plain = sorted(ET.canonicalize(ET.tostring(node, encoding="unicode"), strip_text=True)
                   for node in root.findall("./drawing/board/plain/*")
                   if same_format and node.get("layer") in ("20", "29", "30", "31", "32", "46"))
    return tuple(map(gerbers.copper_id, stack)), signals, holes, plain
