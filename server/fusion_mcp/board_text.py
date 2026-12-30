"""Plan EAGLE PCB text changes and verify exported drawings without a Fusion session."""
import math
import xml.etree.ElementTree as ET
from xml.parsers import expat

from fusion_offline import footprints, land_pattern
from fusion_offline.compiler.canonical import eagle_xml_bytes
from fusion_offline.compiler.model import _MAX_XML_BYTES, _validate_source_xml
from fusion_offline.compiler.native import read_fusion_xml
from fusion_offline.compiler.paths import _read_local_file
from fusion_offline.eagle import parse_rot, population, selected_variant
from fusion_offline.part_placement import reference

from . import commands as C


SILK = {"top_silk": 21, "bottom_silk": 22, "top_doc": 51, "bottom_doc": 52}
# Fusion refuses DISPLAY on the origin layers, aborting the rest of the list.
NO_DISPLAY = {23, 24}
BUILTIN_FONTS = ("VECTOR", "PROPORTIONAL", "FIXED")


def read_board(path):
    try:
        data = _read_local_file(path, _MAX_XML_BYTES)
    except OSError as error:
        raise ValueError(str(error)) from error
    if str(path).lower().endswith(".fbrd"):
        data = read_fusion_xml(data, "board")
    _validate_source_xml(data, path)
    return data


def style(font, font_family, size_mm):
    changes = {}
    if font is not None:
        if font.upper() not in BUILTIN_FONTS or font_family is not None:
            raise ValueError("use font vector, proportional or fixed, or font_family alone")
        changes["font"] = font.upper()
    if font_family is not None:
        font_family = font_family.strip()
        if not font_family.isprintable():
            raise ValueError("font_family must be a single-line font name")
        C.q(font_family)
        changes.update(font="CUSTOM", fontFamily=font_family)
    if size_mm is not None:
        if not math.isfinite(size_mm) or not 0 < size_mm <= 50.8 or C.n(size_mm) == "0":
            raise ValueError("size_mm must be a positive text height up to 50.8 mm")
        changes["size"] = C.n(size_mm)
    if not changes:
        raise ValueError("provide font, font_family or size_mm")
    return changes


def _layer(value):
    layer = SILK.get(value, value)
    if type(layer) is not int or layer in NO_DISPLAY:
        raise ValueError("each target needs a selectable layer number or alias")
    C.layer_token(layer)
    return layer


def _xy(node):
    point = float(node.attrib["x"]), float(node.attrib["y"])
    if not all(map(math.isfinite, point)):
        raise ValueError("expected finite board coordinates")
    return point


def _plain(board, layer, point, text):
    if not all(map(math.isfinite, point)):
        raise ValueError("each target needs finite coordinates")
    matches = [node for node in board.findall("./plain/text")
               if int(node.attrib["layer"]) == layer and math.dist(_xy(node), point) <= .001]
    description = f"text {text!r} on layer {layer} at {point}"
    if len(matches) > 1 or any(a.get("layer") == str(layer) and a.get("display") != "off"
                              and math.dist(_xy(a), point) <= .001
                              for a in board.iterfind("./elements/element/attribute[@x][@y]")):
        raise ValueError(f"ambiguous {description}: multiple text origins at this location")
    if not matches or matches[0].text != text:
        raise ValueError(f"missing {description}")
    return matches[0]


def _element(board, ref):
    elements = [el for el in board.findall("./elements/element")
                if el.get("name", "").casefold() == ref.casefold()]
    if len(elements) != 1 or elements[0].get("name") != ref:
        raise ValueError(f"missing or ambiguous component {ref!r}")
    return elements[0]


def check_pin_labels(xml, labels):
    board = ET.fromstring(xml).find("./drawing/board")
    if board is None or not labels:
        raise ValueError("expected a PCB and at least one pin label")
    checks = []
    for label in labels:
        ref, pad = label["ref"], label["pad"]
        row = {"ref": ref, "pad": pad, "ok": False}
        checks.append(row)
        try:
            element = _element(board, ref)
            package = land_pattern._package(board, element)
            pads = [] if package is None else [p for p in package if p.tag in ("pad", "smd") and p.get("name") == pad]
            if len(pads) != 1:
                raise ValueError(f"missing or ambiguous package or pad {ref}.{pad}")
            _xy(element)
            transform, _, _ = footprints.transform(element)
            x, y = transform(*_xy(pads[0]))
            row["pad_mm"] = [x, y]
            nets = [s.get("name") for s in board.findall("./signals/signal") for c in s.findall("contactref")
                    if c.get("element") == ref and c.get("pad") == pad]
            if len(nets) != 1 or not nets[0]:
                raise ValueError(f"missing or ambiguous contactref for {ref}.{pad}")
            row["net"] = nets[0]
            if row["net"] != label["net"]:
                raise ValueError(f"expected net {label['net']!r}, found {row['net']!r}")
            layer = _layer(label["layer"])
            point = x + label["dx_mm"], y + label["dy_mm"]
            node = _plain(board, layer, point, label["text"])
            row["text_mm"] = list(_xy(node))
            if layer in SILK.values() and parse_rot(node.get("rot"))[1] != (layer in (22, 52)):
                raise ValueError(f"text mirroring disagrees with layer {layer}")
            row["ok"] = True
        except (KeyError, ValueError) as error:
            row["detail"] = str(error)
    return {"ok": all(row["ok"] for row in checks), "checks": checks}


def _select(board, targets):
    selected = {}
    variant = selected_variant(board)
    variants = {v.attrib["name"] for v in board.findall("variantdefs/variantdef")}
    unpopulated = []
    for target in targets:
        if set(target) == {"ref", "label"}:
            ref, label = reference(target["ref"]), target["label"]
            element = _element(board, ref)
            matches = [a for a in element.findall("attribute") if a.get("name") == label]
            if (label not in ("NAME", "VALUE") or element.get("smashed") != "yes" or len(matches) != 1
                    or not {"x", "y", "layer", "size"} <= matches[0].attrib.keys()):
                raise ValueError(f"expected one placed, smashed NAME or VALUE for {ref}>{label}")
            node = matches[0]
            _xy(node)
            layer, pick = _layer(int(node.attrib["layer"])), C.q(f"{ref}>{label}")
            overrides = element.findall("variant")
            if any(v.get("name") not in variants for v in overrides):
                raise ValueError(f"Undeclared assembly variant on {ref}")
            # A value-only override is insufficient evidence to pick a default DNP label.
            enabled = any(v.get("name") == variant and v.get("populate") == "yes" for v in overrides)
            if not population(element, variant) or (not population(element, "") and not enabled):
                unpopulated.append(f"{ref}>{label}")
        elif set(target) == {"text", "x_mm", "y_mm", "layer"}:
            layer = _layer(target["layer"])
            node = _plain(board, layer, (target["x_mm"], target["y_mm"]), target["text"])
            pick = C.pt(*_xy(node))
        else:
            raise ValueError("target needs text, x_mm, y_mm and layer, or ref and label")
        if node in selected:
            raise ValueError(f"repeated target: {target}")
        selected[node] = layer, pick
    if not selected:
        raise ValueError("provide at least one text target")
    blocked = None
    if unpopulated:
        blocked = (f"Assembly variant {variant or '(default)'!r} cannot confirm population of {', '.join(unpopulated)} "
                   "(populate=no). Fusion can silently skip these labels. Edit them offline.")
    return selected, blocked


def _normalized(root):
    ET.indent(root)
    for tag in ("text", "attribute"):
        for node in root.iter(tag):
            if tag == "text" or (node.get("name") in ("NAME", "VALUE") and "x" in node.attrib):
                node.attrib.setdefault("font", "proportional")
            for key in ("font", "fontFamily"):
                if key in node.attrib:
                    node.set(key, node.get(key).casefold())
    return ET.canonicalize(ET.tostring(root))


def _size_matches(original, actual, requested):
    error = abs(actual - requested)
    return actual == requested or (actual > 0 and error <= .0001 and error < abs(original - requested))


def style_edits(before_xml, after_xml, changes):
    """Identify remaining undoable style fields, including a pick on the wrong text."""
    def state(xml):
        if not xml:
            raise ValueError("Missing board export")
        root = ET.fromstring(xml)
        texts = root.findall("./drawing/board/plain/text")
        texts.extend(a for a in root.iterfind("./drawing/board/elements/element/attribute[@x][@y]")
                     if a.get("name") in ("NAME", "VALUE"))
        fields = {}
        for i, node in enumerate(texts):
            if "font" in changes:
                fields[i, "font"] = node.attrib.pop("font", "proportional").casefold()
                fields[i, "fontFamily"] = node.attrib.pop("fontFamily", "").casefold()
            if "size" in changes and "size" in node.attrib:
                fields[i, "size"] = float(node.attrib.pop("size"))
        return _normalized(root), fields

    layout, before = state(before_xml)
    current, after = state(after_xml)
    if current != layout or before.keys() != after.keys():
        raise ValueError("PCB data or editor settings changed outside the text styles. Inspect before undoing")
    edits = set()
    for (i, key), value in after.items():
        if value == before[i, key]:
            continue
        if key == "size":
            matched = _size_matches(before[i, key], value, float(changes[key]))
        elif key == "fontFamily" and key not in changes:
            matched = not value and before[i, "font"] == "custom" and after[i, "font"] == changes["font"].casefold()
        else:
            matched = value == changes[key].casefold()
        if not matched:
            raise ValueError(f"Unrelated {key} change. Inspect the PCB before undoing")
        edits.add((i, key, value))
    return edits


def plan(xml, targets, changes):
    root = ET.fromstring(xml)
    board = root.find("./drawing/board")
    if root.tag != "eagle" or board is None:
        raise ValueError("expected an EAGLE PCB")
    planned, blocked = _select(board, targets)
    by_layer = {}
    for layer, pick in planned.values():
        by_layer.setdefault(layer, []).append(pick)
    commands = []
    for layer, picks in by_layer.items():
        commands.append(f"DISPLAY NONE {layer};")
        for key, value in changes.items():
            token = C.q(value) if key == "fontFamily" else value
            commands.append(f"CHANGE {key.upper()} {token} {' '.join(picks)};")
        commands.append("DISPLAY LAST;")

    baseline = _normalized(root)

    def verify(after_xml):
        try:
            result = ET.fromstring(after_xml)
            board = result.find("./drawing/board")
            if board is None:
                return False, "could not read the PCB after changing text style"
            observed, _ = _select(board, targets)
            for original, node in zip(planned, observed, strict=True):
                if (original.get("font") == "custom" and changes.get("font") in BUILTIN_FONTS
                        and "fontFamily" in original.attrib and "fontFamily" not in node.attrib):
                    node.set("fontFamily", original.get("fontFamily"))
                for key, value in changes.items():
                    if key == "size":
                        matched = _size_matches(float(original.attrib[key]), float(node.attrib[key]), float(value))
                    else:
                        default = "proportional" if key == "font" else ""
                        matched = node.get(key, default).casefold() == value.casefold()
                    if not matched:
                        return False, f"{key} did not match at {planned[original]}"
                    # Restore only approved fields in memory before comparing the entire drawing.
                    if key in original.attrib:
                        node.set(key, original.attrib[key])
                    else:
                        node.attrib.pop(key, None)
            if baseline != _normalized(result):
                return False, "PCB read-back contained changes outside the requested text styles"
        except (KeyError, ValueError, TypeError, ET.ParseError) as error:
            return False, f"could not verify PCB text changes: {error}"
        return True, f"verified text style for {len(planned)} PCB text objects"

    return " ".join(commands) if not blocked else None, verify, blocked


def apply_text_style(xml, targets, *, font=None, font_family=None, size_mm=None):
    """Return verified EAGLE board XML bytes, including labels hidden by the active variant."""
    _validate_source_xml(xml, "board")
    changes = style(font, font_family, size_mm)
    _, verify, _ = plan(xml, targets, changes)
    root = ET.fromstring(xml, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True)))
    selected, _ = _select(root.find("./drawing/board"), targets)
    for node in selected:
        if changes.get("font") in BUILTIN_FONTS and node.get("font", "").casefold() == "custom":
            node.attrib.pop("fontFamily", None)
        for key, value in changes.items():
            node.set(key, value.lower() if key == "font" else value)
    edited = eagle_xml_bytes(root, xml)
    # ElementTree omits comments and processing instructions after the root.
    if not xml.rstrip().endswith(b"</eagle>"):
        parser = expat.ParserCreate("UTF-8")

        def preserve_tail(name):
            nonlocal edited
            if name == "eagle":
                edited = edited.removesuffix(b"\n") + xml[xml.index(b">", parser.CurrentByteIndex) + 1:]

        parser.EndElementHandler = preserve_tail
        parser.Parse(xml, True)
    ok, detail = verify(edited)
    if not ok:
        raise ValueError(detail)
    return edited
