"""KiCad footprint (.kicad_mod) -> library part (library/schema.json format).

Used for footprints that already exist as KiCad files, including the ones
easyeda2kicad produced from EasyEDA/JLC data. Frame conversion: KiCad Y
points down, EAGLE Y points up, so y' = -y and rotations negate; the visual
orientation is unchanged, so EasyEDA-derived footprints stay JLC-native.

- smd pads -> package.smds (roundrect ratio -> roundness %)
- thru_hole pads -> package.pads (rect -> square, else round); an oval drill
  (`(drill oval W H)`, a plated slot) -> a "slot" pad: drill = slot width,
  slot_length = slot length, rot = the slot's long axis
- np_thru_hole pads -> package.holes; an oval drill (an unplated slot, e.g. a
  connector's locating slot) -> package.slots, milled on layer 46
- F.SilkS lines -> package.silk
- F.SilkS filled polygons and circles (KiCad's pin-1 triangle and dot) ->
  package.silk_polys / package.silk_circles
Pad names that EAGLE cannot hold (easyeda2kicad writes 1' and 2' for a
switch's second contact pair) are renamed to the next free numbers, and the
renames are returned so the caller's netlist can follow.
"""

from __future__ import annotations

from collections import Counter
import re


def sexp(text: str):
    toks = re.findall(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()]+', text)
    stack: list[list] = [[]]
    for t in toks:
        if t == "(":
            stack.append([])
        elif t == ")":
            done = stack.pop()
            stack[-1].append(done)
        else:
            stack[-1].append(t[1:-1] if t.startswith('"') else t)
    return stack[0][0]


def _find(node, key):
    return [c for c in node if isinstance(c, list) and c and c[0] == key]


def _one(node, key):
    r = _find(node, key)
    return r[0] if r else None


def _r(v: float) -> float:
    return round(v + 0.0, 4)


def _oval_drill(drill) -> tuple[float, float] | None:
    """(width along the pad's x, height along its y) of `(drill oval W H)`, else None.
    KiCad also writes `(drill oval W)` for a round hole; that is not a slot."""
    if drill and len(drill) >= 4 and drill[1] == "oval":
        w, h = float(drill[2]), float(drill[3])
        if abs(w - h) > 1e-3:
            return w, h
    return None


def _check_apertures(node):
    for field in ("solder_mask_margin", "solder_paste_margin", "solder_paste_margin_ratio"):
        if (entry := _one(node, field)) and float(entry[1]) != 0:
            raise ValueError(f"Unsupported KiCad paste or mask aperture override: {field}")


def validate_pad_names(package: dict) -> None:
    """Fusion needs one unique identifier per physical copper pad, including reused packages."""
    seen = set()
    for pad in package.get("smds", []) + package.get("pads", []):
        name = pad.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Unsupported unnamed physical pad")
        if name.casefold() in seen:
            raise ValueError(f"Unsupported duplicate physical pad name {name!r}; separate pads and explicitly map every connection")
        seen.add(name.casefold())


def footprint_to_part(text: str, *, part_id: str, deviceset: str, prefix: str, device: str = "",
                      pin_names: dict[str, str] | None = None, attributes: dict[str, str] | None = None,
                      jlc_native: bool = False, source: str = "", description: str = "",
                      user_value: bool = False, directions: dict[str, str] | None = None) -> tuple[dict, dict]:
    """Returns (part, renames). Every electrical pad gets a symbol pin. pin_names
    maps source pad names to symbol pin names, defaulting to the pad identifier.
    Repeated labels use NAME@PAD so each terminal can be wired independently."""
    fp = sexp(text)
    _check_apertures(fp)
    if _find(fp, "zone") or _find(fp, "rule_area"):
        raise ValueError("Unsupported KiCad zone/keepout or rule area; conversion would omit its copper restrictions")
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(fp[1]).split(":")[-1])
    smds, pads, holes, slots, silk = [], [], [], [], []
    used: set[str] = set()
    mechanical_pads: set[str] = set()
    renames: dict[str, str] = {}
    raw = [p for p in _find(fp, "pad")]
    source_names = {str(p[1]).casefold() for p in raw}
    numeric = [int(p[1]) for p in raw if str(p[1]).isdigit()]
    nxt = (max(numeric) if numeric else 0) + 1
    for p in raw:
        _check_apertures(p)
        num, kind, shape = str(p[1]), p[2], p[3]
        if kind not in ("smd", "thru_hole", "np_thru_hole"):
            raise ValueError(f"Unsupported KiCad pad type {kind!r} on pad {num}")
        layers = _one(p, "layers")
        if kind == "smd" and (not num or layers and set(layers[1:]) != {"F.Cu", "F.Paste", "F.Mask"}):
            raise ValueError("Unsupported SMD paste/mask aperture or layer selection; explicit copper, paste and mask geometry is required")
        at = _one(p, "at")
        x, y = float(at[1]), -float(at[2])
        rot = (-float(at[3])) % 360 if len(at) > 3 else 0.0
        size = _one(p, "size")
        w, h = float(size[1]), float(size[2])
        if kind == "thru_hole" and (shape not in ("circle", "rect", "oval", "roundrect")
                                    or shape == "rect" and abs(w - h) > .001):
            raise ValueError(f"Unsupported KiCad plated pad shape {shape!r} on pad {num}")
        drill = _one(p, "drill")
        if drill:
            if any(float(value) != 0 for offset in _find(drill, "offset") for value in offset[1:]):
                raise ValueError(f"Unsupported KiCad drill offset on pad {num}")
            drill = [item for item in drill if not isinstance(item, list)]
        dval = float(drill[-1]) if drill and len(drill) > 1 else None
        oval = _oval_drill(drill)
        if oval:
            # the slot's long axis in EAGLE degrees: the pad's rotation, plus 90 when the
            # drill is taller than wide in the pad's own frame
            slot_w, slot_l = min(oval), max(oval)
            axis = (rot + (90 if oval[1] > oval[0] else 0)) % 180
        if kind == "np_thru_hole" and oval:
            slots.append({"x": _r(x), "y": _r(y), "width": _r(slot_w), "length": _r(slot_l), "rot": axis})
            continue
        copperless = kind == "thru_hole" and dval and not oval and max(w, h) <= dval + 1e-3
        if copperless and num:
            raise ValueError(f"Pad {num} has no copper around its drill; correct the footprint or mark the hole as non-plated")
        if kind == "np_thru_hole" or copperless:
            # a "plated" pad no bigger than its drill has no copper ring: a
            # locating-peg hole (EasyEDA exports RJ45 pegs this way)
            holes.append({"x": _r(x), "y": _r(y), "drill": dval or w})
            continue
        if not num:
            # unnamed plated pads are mounting/locating pegs: keep them as
            # unconnected pads (no symbol pin) so the hole is not lost
            mt = 1
            while f"MT{mt}" in mechanical_pads or f"mt{mt}" in source_names:
                mt += 1
            num = f"MT{mt}"
            mechanical_pads.add(num)
        if not re.fullmatch(r"[A-Za-z0-9_$+\-.]+", num):
            renames.setdefault(num, str(nxt))
            if renames[num] == str(nxt):
                nxt += 1
            num = renames[num]
        if kind == "smd":
            rr = _one(p, "roundrect_rratio")
            if (shape not in ("rect", "roundrect", "circle", "oval")
                    or _one(p, "chamfer") or _one(p, "chamfer_ratio")):
                raise ValueError(f"Unsupported KiCad SMD pad shape {shape!r} on pad {num}")
            roundness = int(round(float(rr[1]) * 200)) if rr else 0
            if shape in ("circle", "oval"):
                roundness = 100
            smds.append({"name": num, "x": _r(x), "y": _r(y), "dx": _r(w), "dy": _r(h),
                         "roundness": roundness, "rot": rot})
        elif oval:
            # a plated slot: Fusion's SLOT pad is `diameter` wide around a slot_length x drill
            # slot (copper length = slot_length + diameter - drill). Verified on 2706.1.14:
            # PAD <d> SLOT R<a>, then CHANGE SLOTLENGTH <l> at the pad
            pads.append({"name": num, "x": _r(x), "y": _r(y), "drill": _r(slot_w),
                         "diameter": _r(min(w, h)), "shape": "slot", "slot_length": _r(slot_l),
                         "rot": axis, "kicad_size": [_r(w), _r(h)]})
        else:
            if shape in ("oval", "roundrect") and abs(w - h) > 1e-3 and max(w, h) / min(w, h) < 1.6:
                # a near-round oval (Mini-Fit's 2.7 x 3.3) as a LONG pad would be
                # stretched to 2:1 by the board-wide elongation rule and overlap
                # its neighbours: use a round pad on the short side
                pads.append({"name": num, "x": _r(x), "y": _r(y), "drill": dval or 0.8,
                             "diameter": _r(min(w, h)), "shape": "round", "rot": rot,
                             "kicad_size": [_r(w), _r(h)]})
            elif shape in ("oval", "roundrect") and abs(w - h) > 1e-3:
                # Fusion pads cannot take a per-pad elongation: a LONG pad is
                # `diameter` wide and (1 + psElongationLong) x long, set by the
                # design rule (100 % by default). Keep the narrow side and turn the
                # long axis to match the KiCad pad.
                pads.append({"name": num, "x": _r(x), "y": _r(y), "drill": dval or 0.8,
                             "diameter": _r(min(w, h)), "shape": "long",
                             "rot": (rot + (90 if h > w else 0)) % 360,
                             "kicad_size": [_r(w), _r(h)]})
            else:
                pads.append({"name": num, "x": _r(x), "y": _r(y), "drill": dval or 0.8,
                             "diameter": _r(max(w, h)), "shape": "square" if shape == "rect" else "round",
                             "rot": rot})
        used.add(num)
    for ln in _find(fp, "fp_line"):
        layer = _one(ln, "layer")
        if layer and layer[1] == "F.SilkS":
            s, e = _one(ln, "start"), _one(ln, "end")
            silk.append([_r(float(s[1])), _r(-float(s[2])), _r(float(e[1])), _r(-float(e[2]))])
    silk_polys, silk_circles = [], []
    for pl in _find(fp, "fp_poly"):
        layer = _one(pl, "layer")
        if layer and layer[1] == "F.SilkS":
            pts = [[_r(float(q[1])), _r(-float(q[2]))] for q in _find(_one(pl, "pts") or [], "xy")]
            if len(pts) >= 3:
                silk_polys.append(pts)
    for c in _find(fp, "fp_circle"):
        layer = _one(c, "layer")
        if layer and layer[1] == "F.SilkS":
            ctr, end = _one(c, "center"), _one(c, "end")
            fill = _one(c, "fill")
            cx, cy = float(ctr[1]), -float(ctr[2])
            r = ((float(end[1]) - float(ctr[1])) ** 2 + (float(end[2]) - float(ctr[2])) ** 2) ** 0.5
            silk_circles.append({"x": _r(cx), "y": _r(cy), "r": _r(r),
                                 "filled": bool(fill and len(fill) > 1 and fill[1] in ("yes", "solid"))})

    package = {"name": name, "smds": smds, "pads": pads, "holes": holes, "slots": slots, "silk": silk,
               "silk_polys": silk_polys, "silk_circles": silk_circles, "jlc_native": jlc_native}
    if mechanical_pads:
        package["mechanical_pads"] = sorted(mechanical_pads)
    validate_pad_names(package)
    pins = _symbol_pins(used - mechanical_pads, renames, pin_names or {}, directions or {})
    part = {
        "id": part_id, "deviceset": deviceset, "device": device, "description": description,
        "prefix": prefix, "user_value": user_value,
        "package": package,
        "symbol": {"name": deviceset, "pins": pins},
        "attributes": attributes or {},
        "metadata": {"source": source or f"kicad:{fp[1]}", "maintainer": "", "verified": False,
                     "notes": f"converted from KiCad footprint {fp[1]}"},
    }
    return part, renames


def _symbol_pins(electrical_pads: set[str], renames: dict, pin_names: dict, directions: dict) -> list[dict]:
    """Give each terminal its own pin, including repeated functions and no-connects."""
    original_names = {renamed: original for original, renamed in renames.items()}
    unknown = set(pin_names) - electrical_pads - set(renames)
    if unknown:
        raise ValueError(f"pin_names names unknown electrical pads: {sorted(unknown)}")
    labels = {}
    unnamed = set()
    for pad in sorted(electrical_pads, key=lambda s: (len(s), s)):
        original = original_names.get(pad, pad)
        if original not in pin_names and pad not in pin_names:
            unnamed.add(pad)
        labels[pad] = pin_names.get(original, pin_names.get(pad, pad))

    counts = Counter(label.upper() for label in labels.values())
    pins = []
    for i, (pad, label) in enumerate(labels.items()):
        if not label.strip():
            raise ValueError(f"Empty pin name for pad {pad}")
        name = label
        if counts[label.upper()] > 1:
            if pad in unnamed:
                raise ValueError(f"Default pin name {label!r} conflicts with an explicit pin name; give both pads explicit names")
            name = f"{label}@{pad}"
            if name.upper() in counts:
                raise ValueError(f"Generated pin name {name!r} conflicts with an explicit pin name")
        pins.append({"name": name, "pad": pad, "direction": directions.get(name, directions.get(label, "pas")),
                     "side": "left" if i < (len(labels) + 1) // 2 else "right"})
    unknown_directions = set(directions) - set(labels.values()) - {p["name"] for p in pins}
    if unknown_directions:
        raise ValueError(f"directions name unknown pins: {sorted(unknown_directions)}")

    return pins
