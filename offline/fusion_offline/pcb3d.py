"""Read-only comparison of a supplied PCB-frame inspection with nominal ECAD geometry."""
from collections import Counter
import math

from . import design, eagle, footprints, gerbers


def _finite(values, count):
    if len(values) != count or not all(type(v) in (float, int) and math.isfinite(v) for v in values):
        raise ValueError(f"Expected {count} finite inspection values")


def _delta(expected, actual):
    return [round(a-b, 9) for a, b in zip(actual, expected, strict=True)]


def _status(expected, actual):
    if max(map(abs, _delta(expected, actual))) <= 1e-8:
        return "exact"
    # A small displacement by itself is not evidence of decimal rounding.
    if all(any(abs(round(e, digits) - a) <= 1e-8 for digits in range(3, 9))
           for e, a in zip(expected, actual, strict=True)):
        return "rounded"
    return "offset"


def compare(root, occurrences, cylinders):
    """Check XY, both in-plane axes and side, plus one cylinder per bore or slot end."""
    board = root.find("./drawing/board")
    elements = board.findall("elements/element")
    packages = footprints.packages(board)
    if (len(packages) != len(board.findall("libraries/library/packages/package"))
            or any((el.get("library"), el.get("package")) not in packages for el in elements)):
        raise ValueError("Incomplete package geometry in board")
    poses = {o["ref"]: o["matrix"] for o in occurrences}
    if (len(poses) != len(occurrences) or len({el.attrib["name"] for el in elements}) != len(elements)
            or any(not ref for ref in poses)):
        raise ValueError("Missing or duplicate occurrence identity")
    counts = {name: Counter() for name in ("occurrences", "round_holes", "slots")}
    differences = []

    def record(kind, source, status, **details):
        counts[kind][status] += 1
        if status not in ("exact", "rounded"):
            differences.append(dict(kind=kind, source=source, status=status, **details))

    for el in elements:
        ref = el.attrib["name"]
        if ref not in poses:
            record("occurrences", ref, "missing")
            continue
        matrix = poses.pop(ref)
        _finite(matrix, 16)
        angle, mirror = eagle.parse_rot(el.get("rot"))
        c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        sign = -1 if mirror else 1
        # EAGLE rotates, then reflects X. The board does not specify the model's Z offset.
        expected = [sign*c, -sign*s, 0, float(el.attrib["x"]), s, c, 0, float(el.attrib["y"]),
                    0, 0, sign, matrix[11], 0, 0, 0, 1]
        _finite(expected, 16)
        delta = _delta(expected, matrix)
        axes = max(abs(v) for i, v in enumerate(delta) if i not in (3, 7))
        status = "orientation" if axes > 1e-6 else _status(expected, matrix)
        record("occurrences", ref, status, dx_mm=delta[3], dy_mm=delta[7], max_axis_error=axes)
    for ref in poses:
        record("occurrences", ref, "extra")

    nominal, _ = gerbers.design_holes(root, design=design.parse_board_design(root))
    expected = [("round_holes", owner, [(x, y, d)])
                for owner, (d, x, y) in zip(nominal.owners, nominal.holes, strict=True)]
    expected.extend(("slots", slot.source, [(*slot.start, slot.width), (*slot.end, slot.width)])
                    for slot in nominal.slots)
    actual = [(c["x_mm"], c["y_mm"], c["diameter_mm"]) for c in cylinders]
    points = [p for _, _, group in expected for p in group]
    for p in points + actual:
        _finite(p, 3)
        if p[2] <= 0:
            raise ValueError("Cylinder diameters must be positive")
    if not elements and not points:
        raise ValueError("No nominal geometry to compare")
    # The 50 µm neighbourhood diagnoses small displacements. It is never a pass tolerance.
    candidates = [[i for i, a in enumerate(actual) if math.hypot(a[0]-x, a[1]-y) <= .05] for x, y, _ in points]
    uses = Counter(i for group in candidates for i in group)
    matches = iter(candidates)
    for kind, owner, group in expected:
        states, details = [], []
        for p in group:
            hits = next(matches)
            row = dict(expected_mm=p)
            if not hits:
                state = "missing"
            elif len(hits) != 1 or uses[hits[0]] != 1:
                state = "ambiguous"
            else:
                observed = actual[hits[0]]
                dx, dy, dd = _delta(p, observed)
                state = _status(p, observed)
                row.update(observed_mm=observed, dx_mm=dx, dy_mm=dy, diameter_delta_mm=dd)
            details.append(dict(row, status=state))
            states.append(state)
        worst = max(states, key=("exact", "rounded", "offset", "missing", "ambiguous").index)
        record(kind, owner, worst, cylinders=details)
    extras = [a for i, a in enumerate(actual) if not uses[i]]
    status = "mismatch" if differences or extras else "rounded" if any(c["rounded"] for c in counts.values()) else "exact"
    return dict(ok=status in ("exact", "rounded"), status=status, counts={k: dict(v) for k, v in counts.items()},
                differences=differences, extra_cylinders_mm=extras, rounding_mm=.0005,
                scope="PCB-frame XY, orientation, side and drill cylinders. Model Z, body shape and pull state excluded.")
