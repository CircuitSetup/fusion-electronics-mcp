"""Part and net lookups over a single export. No data survives the tool call."""
from collections import defaultdict
from functools import cached_property

from fusion_offline.review import overbar


class DesignLookup:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.sch = snapshot.schematic() if snapshot.sch_xml else None
        self.by_part = defaultdict(list)
        self.pins = defaultdict(list)
        self.connections = {}
        if self.sch:
            for pin in self.sch.pins:
                self.by_part[pin.part].append(pin)
                self.pins[pin.part, pin.gate, pin.pin].append(pin)
            for net in self.sch.nets.values():
                for ref in net.pins:
                    self.connections.setdefault((ref.part, ref.gate, ref.pin), net.name)

    @cached_property
    def elements(self):
        return {e.name: e for e in self.snapshot.fab().elements} if self.snapshot.board_xml else {}

    @cached_property
    def board(self):
        return self.snapshot.board() if self.snapshot.board_xml else None

    def _pin(self, pin):
        # Preserve SchematicDesign.pin's ambiguity check without rescanning the whole sheet.
        matches = self.pins.get((pin.part, pin.gate, pin.pin), ())
        if len(matches) > 1:
            raise ValueError(f"Ambiguous pin {pin.part}.{pin.pin}; specify its gate")
        return matches[0] if matches else None

    def part(self, ref):
        el = self.elements.get(ref)
        part = self.sch.parts.get(ref) if self.sch else None
        if not el and not part:
            return None
        out = {"ref": ref}
        if el:
            out["board"] = {"x_mm": el.x, "y_mm": el.y, "angle": el.angle,
                            "side": "bottom" if el.mirror else "top", "package": el.package,
                            "library": el.library, "attributes": el.attrs}
        if part:
            pins = []
            for pin in self.by_part[ref]:
                self._pin(pin)
                pins.append({"pin": pin.pin, "pad": pin.pad, "direction": pin.direction,
                             "net": self.connections.get((ref, pin.gate, pin.pin)), "sheet": pin.sheet,
                             "x_mm": pin.x, "y_mm": pin.y})
            out["schematic"] = {"deviceset": part.deviceset, "device": part.device, "library": part.library,
                                "value": part.value, "user_value": part.user_value,
                                "attributes": part.attributes, "pins": pins}
        return out

    def net(self, name):
        net = self.sch.nets.get(name) if self.sch else None
        signal = self.board.signals.get(name) if self.board else None
        if not net and not signal:
            return None
        out = {"name": name}
        if "!" in name:
            out["overbar"] = overbar(name)
        if net:
            out["schematic"] = {"class": net.net_class, "sheets": sorted(set(net.sheets)),
                                "pins": [{"part": r.part, "pin": r.pin,
                                          "direction": getattr(self._pin(r), "direction", None)}
                                         for r in net.pins]}
        if signal:
            out["board"] = {
                "class": signal.net_class, "contacts": [f"{e}.{p}" for e, p in signal.contacts],
                "length_mm": round(sum(w.length for w in signal.wires if w.layer != 19), 3),
                "unrouted_mm": round(sum(w.length for w in signal.wires if w.layer == 19), 3),
                "length_by_layer_mm": {self.board.layers.get(k, str(k)): round(v, 3)
                                       for k, v in signal.length_by_layer().items()},
                "widths_mm": sorted({round(w.width, 4) for w in signal.wires}),
                "vias": [{"x_mm": v.x, "y_mm": v.y, "drill_mm": v.drill, "extent": v.extent}
                         for v in signal.physical_vias(self.board.copper_layers)],
                "polygons": signal.polygons,
            }
        return out
