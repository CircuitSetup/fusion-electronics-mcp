"""Bundled design-rule (.edru) and layer-stackup (.estackup) files for common fab processes.

Fusion cannot load rules from a script, so these are files to load by hand: rules in the DRC
dialog (Rules > Load), a stackup in the Layer Stack Manager (Load). Each .edru also carries its
stackup, so loading the rules alone sets both. Values are from the fab's published capabilities
and impedance calculator; check them against the fab before ordering.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from fusion_offline import stackup as SU

DATA = os.path.join(os.path.dirname(__file__), "data")
_KEYS = {"mdWireWire": "wire_to_wire", "mdWirePad": "wire_to_pad", "mdPadVia": "pad_to_via",
         "mdCopperDimension": "copper_to_edge", "msWidth": "min_width", "msDrill": "min_drill"}


def catalog() -> list[dict]:
    out = []
    rdir = os.path.join(DATA, "rules")
    for f in sorted(os.listdir(rdir)):
        if not f.endswith(".edru"):
            continue
        path = os.path.join(rdir, f)
        raw = Path(path).read_bytes()
        text = raw.decode("utf-8", "replace")
        st = SU.parse_stackup(raw)
        name = (re.search(r'<designrules name="([^"]*)"', text) or [None, f[:-5]])[1]
        rules = {nice: v.group(1) for k, nice in _KEYS.items()
                 if (v := re.search(r'name="' + k + r'" value="([^"]*)"', text))}
        stack = os.path.join(DATA, "stackups", f[:-5] + ".estackup")
        out.append({
            "name": name,
            "rules_file": path,
            "stackup_file": stack if os.path.exists(stack) else None,
            "copper_layers": len(st.copper) if st else None,
            "board_thickness_mm": round(st.total_mm(), 3) if st else None,
            "dielectrics": [{"layer": l.name, "kind": l.kind, "thickness_mm": l.thickness_mm, "er": l.er}
                            for l in (st.layers if st else []) if l.kind in ("Prepreg", "Core")],
            "rules": rules,
        })
    return out


def copy_to(folder: str) -> list[str]:
    """Copy bundled presets without replacing user presets with the same name."""
    destination = Path(folder)
    destination.mkdir(parents=True, exist_ok=True)
    sources = [p for sub in ("rules", "stackups") for p in sorted(Path(DATA, sub).iterdir())]
    pending = []
    for source in sources:
        target = destination / source.name
        content = source.read_bytes()
        try:
            existing = target.read_bytes()
        except FileNotFoundError:
            pending.append((target, content))
        else:
            if existing != content:
                raise ValueError(f"Preset already exists with different contents: {target}")
    for target, content in pending:
        with target.open("xb") as output:
            output.write(content)
    return [str(destination / source.name) for source in sources]
