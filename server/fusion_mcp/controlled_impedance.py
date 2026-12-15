"""Bind sizing, routing and review to the same saved PCB and manufacturer evidence."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
import json
import math
from pathlib import Path
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

from fusion_offline import design, impedance, impedance_check, net_classes, pairs, router, stackup, stitch
from . import design_requirements as requirements


_OBSTACLE_RULES = {
    "is_smd": ("WireSmd",), "is_pad": ("WirePad",),
    "is_pad_smd": ("WirePad", "WireSmd"), "is_via": ("WireVia",),
}


def read_plan(plan_file):
    """Recheck both source and extracted preset. An earlier successful check can go stale."""
    try:
        plan = json.loads(Path(plan_file).read_text(encoding="utf-8-sig"))
        if not isinstance(plan, dict) or plan.get('version') != 1 or not plan.get('board_id'):
            raise ValueError("Use the plan_file returned by prepare_layer_stack")
        url = urlparse(str(plan.get("source_url") or ""))
        if url.scheme != "https" or not url.hostname:
            raise ValueError("Missing manufacturer HTTPS source in stack plan")
        source = Path(plan["source_file"]).read_bytes()
        prepared = Path(plan["file"]).read_bytes()
        if sha256(source).hexdigest() != plan["source_sha256"]:
            raise ValueError("Manufacturer stack source changed. Run prepare_layer_stack again")
        if sha256(prepared).hexdigest() != plan["sha256"]:
            raise ValueError("Prepared stack file changed. Run prepare_layer_stack again")
        source_xml = ET.fromstring(source)
        profile = stackup.validate_stackup(source_xml)
        if profile != stackup.validate_stackup(prepared):
            raise ValueError("Prepared stack differs from the manufacturer's physical stack")
        stackup.validate_layer_roles(plan["layer_roles"], len(profile["copper_layers"]))
        return plan, profile, source_xml
    except (OSError, KeyError, TypeError, ET.ParseError) as exc:
        raise ValueError(f"Cannot verify stack plan and manufacturer source. Use prepare_layer_stack ({exc})") from None


def _rule_limits(documents, classes):
    """Use the strictest applicable trace rule, including V2 rules absent from the export."""
    width = gap = 0
    obstacles = dict.fromkeys(("WireSmd", "WirePad", "WireVia"), 0.0)
    by_class = {}

    def wire(scope):
        # Keep unrecognized expressions conservative. Known non-wire scopes cannot
        # set the spacing between two signal traces.
        if scope in _OBSTACLE_RULES or scope == "is_hole":
            return False
        ids = net_classes._class_numbers(scope)
        return not ids or not classes.isdisjoint(ids)

    for root in documents:
        # Older exports use the pad clearance for SMDs unless a separate value exists.
        params = {p.get("name"): p.get("value") for p in root.iter("param")}
        params.setdefault("mdWireSmd", params.get("mdWirePad"))
        for kind in obstacles:
            obstacles[kind] = max(obstacles[kind], net_classes._mm(params.get("md" + kind)) or 0)
        width = max(width, net_classes._mm(params.get("msWidth")) or 0)
        gap = max(gap, net_classes._mm(params.get("mdWireWire")) or 0)
        for row in root.iter("rule"):
            if row.get("enabled", "yes") != "yes":
                continue
            one, other = row.get("onescope"), row.get("otherscope")
            if row.get("type") == "Minimum Copper Width" and wire(one):
                width = max(width, impedance.positive(net_classes._mm(row.get("value")), "width rule"))
            if row.get("type") != "Copper Clearance" or row.get("samesignal") == "yes":
                continue
            if wire(one) and wire(other):
                gap = max(gap, impedance.positive(net_classes._mm(row.get("value")), "spacing rule"))
            # Either side can be the trace. Keep obstacle spacing out of the impedance solver.
            for trace, obstacle in ((one, other), (other, one)):
                if not wire(trace):
                    continue
                for kind in _OBSTACLE_RULES.get(obstacle, ()):
                    distance = impedance.positive(net_classes._mm(row.get("value")), "spacing rule")
                    obstacles[kind] = max(obstacles[kind], distance)
                for number in net_classes._class_numbers(obstacle):
                    distance = impedance.positive(net_classes._mm(row.get("value")), "spacing rule")
                    by_class[number] = max(by_class.get(number, 0), distance)
    return width, gap, obstacles, by_class


class CheckedBoard:
    """One guarded snapshot for a tool call. No cached stack or geometry across calls."""
    def __init__(self, session, plan_file, nets):
        if len(nets) not in (1, 2) or len(set(nets)) != len(nets) or any(not n.strip() for n in nets):
            raise ValueError("Supply one net or two distinct nets in positive, negative order")
        self.nets = nets
        self.session = session
        self.plan_file = plan_file
        self.plan, profile, self.source = read_plan(plan_file)
        self.doc = session.context().get("active_document") or {}
        if (self.doc.get("kind") != "board" or not self.doc.get("document_id")
                or requirements.identity(self.doc) != self.plan["board_id"]):
            raise ValueError("Activate the same PCB board used to prepare the manufacturer stack")
        if self.doc.get("modified") is not False or self.doc.get("saved") is not True:
            raise ValueError("Use a saved, unmodified board. The native stack can be stale until saved")
        doc_id = self.doc["document_id"]
        self.guard = dict(expected_document_id=doc_id, target_document_id=doc_id)
        self.snap = session.snapshot(schematic=False, editor="board", **self.guard)
        self.root = design.read_xml(self.snap.board_xml)
        self.board = design.parse_board_design(self.root)
        layers = impedance.export_layers(self.board)
        for net in nets:
            if net not in self.board.signals:
                raise ValueError(f"Unknown board net {net!r}")
        self.rules = session.bridge.call("design_rules", self.guard, timeout=60)
        self.stack = impedance.Stack(self.rules["xml"], self.plan["layer_roles"], layers)
        if self.stack.profile != profile:
            raise ValueError("Saved native stack differs from the manufacturer. Import, save and check_layer_stack")
        self.constraints = requirements.bound(session, document=self.doc)
        self._confirm_document()

    def _confirm_document(self):
        current = self.session.context().get("active_document") or {}
        if any(current.get(k) != self.doc.get(k) for k in
               ("document_id", "kind", "version", "data_file_id", "saved", "modified")):
            raise ValueError("Active board changed during impedance verification")

    def measured_board(self):
        if not self.rules.get("path"):
            return None
        try:
            raw = Path(self.rules["path"]).read_bytes()
            native = design.read_xml(raw)
        except (OSError, ET.ParseError) as exc:
            raise ValueError(f"Cannot verify native copper ({exc})") from None
        if stackup.validate_stackup(native) != self.stack.profile:
            raise ValueError("Native copper belongs to a different physical stack")
        self.native_hash = sha256(raw).digest()
        self._confirm_document()
        return native

    def before_dispatch(self):
        """Revalidate data missing from the EAGLE export after planning and pre-write DRC."""
        if read_plan(self.plan_file)[0] != self.plan:
            raise ValueError("Manufacturer stack plan changed during routing")
        current = self.session.bridge.call("design_rules", self.guard, timeout=60)
        try:
            unchanged = (current == self.rules and
                         sha256(Path(current["path"]).read_bytes()).digest() == self.native_hash)
        except OSError:
            unchanged = False
        if not unchanged:
            raise ValueError("Saved stack, rules or filled copper changed during routing")
        self._confirm_document()

    def evidence(self):
        return dict(board_id=self.plan["board_id"], board_version=self.doc.get("version"),
                    source_url=self.plan["source_url"], source_sha256=self.plan["source_sha256"],
                    stack_sha256=self.plan["sha256"], layer_map=dict(zip(self.stack.layers, self.stack.native)),
                    nets=self.nets)

    def limits(self, layer=None, min_width=None, min_gap=None):
        """Use the same lower bounds for planned traces and actual copper."""
        native = ET.fromstring(self.rules["xml"])
        # Resolve native rules by both scopes below. The generic class summary
        # flattens rules to other classes and object types into one clearance.
        classes = net_classes.effective(self.root, None)
        ids = {s.get('class') or '0' for s in self.root.iterfind('./drawing/board/signals/signal')
               if s.get('name') in self.nets}
        documents = self.root.find('./drawing/board/designrules'), native, self.source
        width, gap, obstacles, by_class = _rule_limits(documents, ids)
        if len(self.nets) == 2:
            gap = max(gap, router._class_gaps(self.root, self.nets[0]).get(self.nets[1], 0))
        if min_width is not None:
            width = max(width, impedance.positive(min_width, 'min_width_mm'))
        if min_gap is not None:
            gap = max(gap, impedance.positive(min_gap, 'min_gap_mm'))
        for net in self.nets:
            cls = classes.get(self.board.signals[net].net_class, {})
            gap = max(gap, cls.get('clearance_mm') or 0)
            width, opts = requirements.route_options(self.constraints, net,
                max(width, cls.get('width_mm') or 0), clearance=gap, vias=False)
            if layer is not None and 'layers' in opts and layer not in opts['layers']:
                raise ValueError(f"Bound requirements exclude {net} from layer {layer}")
            gap = opts['clearance']
        return width, gap, obstacles, by_class

    def _net_clearances(self, match):
        by_class = match['class_clearances_mm']
        limits = {s.get('name'): by_class.get(s.get('class') or '0', 0)
                  for s in self.root.iterfind('./drawing/board/signals/signal')}
        for name in self.nets:
            for other, distance in router._class_gaps(self.root, name).items():
                limits[other] = max(limits[other], distance)
        return limits

    def solve(self, layer, target, tolerance, grid, min_width, min_gap, max_width, max_gap):
        section = self.stack.section(layer)
        for _, name in section.references:
            if name in self.nets:
                raise ValueError("A routed signal cannot be its own reference plane")
            if name not in self.board.signals:
                raise ValueError(f"Reference net {name!r} is missing from the saved board")
        width, gap, obstacles, by_class = self.limits(layer, min_width, min_gap)
        if not width or not gap:
            raise ValueError("Define trace and spacing limits in the board rules or pass min_width_mm and min_gap_mm")
        pitch = None
        if len(self.nets) == 2:
            pads = stitch.pad_centres(self.root)
            p, n = (pads.get(net, []) for net in self.nets)
            if len(p) == len(n) == 2:
                pitch = min(math.dist(a[:2], b[:2]) for a in p for b in n)
        solved = impedance.solve(section, target, len(self.nets) == 2, min_width_mm=width,
                                 min_gap_mm=gap, max_width_mm=max_width, max_gap_mm=max_gap,
                                 grid_mm=grid, tolerance_pct=tolerance, pad_pitch_mm=pitch)
        return dict(**self.evidence(), **solved, layer=layer, section=asdict(section),
                    pad_pitch_mm=pitch, obstacle_clearances_mm=obstacles, class_clearances_mm=by_class,
                    limitations=["Nominal cross-section estimate. Confirm with the manufacturer's solver.",
                                 "Reference coverage needs saved native fill and check_trace_impedance."])

    def _single(self, match, start, end):
        name, = self.nets
        layer = match['layer']
        if not start or not end or start == end:
            raise ValueError("Provide two different from_pad and to_pad names, e.g. J1.1 and U1.2")

        def pad(key):
            ref, _, pin = key.partition('.')
            x, y, layers, net = router.pad_target(self.root, ref, pin)
            if net != name or layer not in layers:
                raise ValueError(f"{key} must be on {name} and accessible on the matched layer")
            return x, y

        width = match['width_mm']
        result = router.route(self.root, name, pad(start), (layer,), pad(end), (layer,),
                              width=width, clearance=match['min_gap_mm'], layers=(layer,), vias=False,
                              neck_len=0, min_width_mm=width, auto_via_diameter=False,
                              wire_clearances=match['obstacle_clearances_mm'],
                              net_clearance=self._net_clearances(match))
        traces = [(name, pts) for _, pts, _ in result.pieces(width)]
        ok = (traces and not result.problems and not result.vias and
              all(lay == layer and w == width for lay, _, w in result.pieces(width)))
        return result.as_dict(), traces if ok else []

    def _pair(self, match, centreline, max_skew_mm):
        if not centreline or len(centreline) < 2 or any(
                len(pt) not in (2, 3) or not all(map(math.isfinite, pt)) for pt in centreline):
            raise ValueError("Supply the coupled route centreline_mm with at least two finite [x, y] points")
        if not math.isfinite(max_skew_mm) or max_skew_mm < 0:
            raise ValueError("max_skew_mm must be finite and nonnegative")
        layer = match['layer']
        if layer not in (self.stack.layers[0], self.stack.layers[-1]):
            raise ValueError("Coupled routing requires an outer layer. Inner-layer sizing remains available")
        plan = pairs.plan_pair(self.root, *self.nets, centreline, match['width_mm'], match['gap_mm'],
                               layer=layer, other_layer=self.stack.layers[-1] if layer == 1 else 1,
                               max_skew_mm=max_skew_mm, margin=.01, net_clearance=self._net_clearances(match),
                               clearance=match['min_gap_mm'], wire_clearances=match['obstacle_clearances_mm'],
                               pair_clearance=match['min_gap_mm'], min_width=match['min_width_mm'],
                               layer_depths=self.stack.depth, neck_down=False)
        if not plan['ok'] or any(plan[k]['vias'] or not plan[k]['traces'] for k in ('p','n')):
            return plan, []
        return plan, [(plan[k]['net'], trace['points']) for k in ('p','n') for trace in plan[k]['traces']]

    def audit_route(self, board, match):
        """Check both the preview and the actual traces against the pre-write reference fill."""
        return impedance_check.audit(board, self.stack, self.saved_copper, self.nets,
                                     match['target_ohm'], match['tolerance_pct'],
                                     min_gap_mm=match['min_gap_mm'], min_width_mm=match['min_width_mm'])

    def preview(self, match, start, end, centreline, max_skew_mm):
        """Apply the proposed paths to an in-memory copy and screen every segment before dispatch."""
        for name in self.nets:
            signal = self.board.signals[name]
            if (any(w.layer != 19 for w in signal.wires) or signal.vias
                    or signal.native_stitches or signal.polygons or len(signal.contacts) != 2):
                raise ValueError("Use unrouted two-pad nets. Check existing traces with check_trace_impedance")
        if len(self.nets) == 1:
            if centreline is not None:
                raise ValueError("Use from_pad and to_pad for one net")
            plan, traces = self._single(match, start, end)
        else:
            if start or end:
                raise ValueError("Use centreline_mm for a differential pair")
            plan, traces = self._pair(match, centreline, max_skew_mm)
        result = dict(match=match, plan=plan, written=False, status="blocked")
        if not traces:
            result["reason"] = "No conflict-free route on the matched layer"
            return result, []
        proposed = deepcopy(self.root)
        signals = {n.get('name'): n for n in proposed.iterfind('./drawing/board/signals/signal')}
        for name in self.nets:
            for airwire in signals[name].findall("wire[@layer='19']"):
                signals[name].remove(airwire)
        for name, path in traces:
            for a, b in zip(path, path[1:]):
                ET.SubElement(signals[name], 'wire', layer=str(match['layer']), width=str(match['width_mm']),
                              x1=str(a[0]), y1=str(a[1]), x2=str(b[0]), y2=str(b[1]),
                              curve=str(b[2] if len(b) > 2 else 0))
        planned = design.parse_board_design(proposed)
        result['length_mm'] = {name: planned.signals[name].length for name in self.nets}
        self.saved_copper = self.measured_board()
        result['audit'] = self.audit_route(planned, match)
        if result['audit']['status'] != 'within_estimate':
            result['reason'] = "Resolve impedance or reference coverage findings before routing"
            return result, []
        requirements.guard(self.session, self.root, proposed, self.constraints)
        result['status'] = 'preview'
        return result, traces
