"""Compare reviewed land-pattern dimensions with the placed package in a PCB export."""

import math

from .eagle import Pad, parse_rot
from . import land_pattern_profiles
from .pin_evidence import finding, review_status


# Accommodate decimal export precision. Dimensional allowances come from the drawing.
EXPORT_EPSILON = 0.000001


def _number(value):
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return value
    except OverflowError:
        pass
    return None


def _xml_number(node, attribute, default=None, *, positive=False):
    try:
        value = _number(float(node.get(attribute, default)))
    except (ValueError, TypeError, OverflowError):
        return None
    return value if value is not None and (not positive or value > 0) else None


def _offset(node, anchor, axis):
    coord = _xml_number(node, axis)
    origin = _xml_number(anchor, axis) if anchor is not None else None
    return _number(round(coord - origin, 9)) if coord is not None and origin is not None else None


def _measurement(observed, expected, *, minimum=None, resolution=0):
    bounds = expected if isinstance(expected, list) else [expected, expected]
    if len(bounds) != 2 or any(_number(value) is None for value in bounds):
        return 'unknown', None
    low, high = bounds
    if low > high or (minimum is not None and low < minimum):
        return 'unknown', None
    if observed is None:
        return 'unknown', expected
    tolerance = EXPORT_EPSILON + (0 if isinstance(expected, list) else resolution / 2)
    return ('pass' if low - tolerance <= observed <= high + tolerance else 'fail'), expected


def _package(board, element):
    libraries = board.findall('./libraries/library')
    urn = element.get('library_urn')
    matches = [package for library in libraries if library.get('name') == element.get('library')
               and (not urn or urn == library.get('urn')) for package in library.findall('./packages/package')
               if package.get('name') == element.get('package')]
    return matches[0] if len(matches) == 1 else None


def _turn(pattern, pads, anchor):
    if 'axis_pad' not in pattern:
        return 0
    axis = pattern['axis_pad']
    pad = pads.get(axis.casefold()) if isinstance(axis, str) else None
    if pad is None or anchor is None:
        return None
    x, y = (_offset(pad, anchor, direction) for direction in ('x', 'y'))
    return round(math.atan2(y, x) / (math.pi / 2)) % 4 if x is not None and y is not None else None


def _pad_dimensions(pad, anchor, turn, *, explicit_rotation=False):
    x, y = (_offset(pad, anchor, axis) for axis in ('x', 'y'))
    if turn is None:
        x = y = None
    elif x is not None and y is not None:
        x, y = ((x, y), (y, -x), (-x, -y), (-y, x))[turn]
    elif turn:
        x = y = None
    dimensions = {'x_mm': x, 'y_mm': y}
    if pad.tag == 'smd':
        try:
            rotation, mirrored = parse_rot(pad.get('rot'))
            rotation = None if mirrored or turn is None else (rotation - turn * 90) % 180
        except ValueError:
            rotation = None
        dx = _xml_number(pad, 'dx', positive=True)
        dy = _xml_number(pad, 'dy', positive=True)
        width, height = None, None
        if rotation is not None and math.isclose(rotation, 90, rel_tol=0, abs_tol=EXPORT_EPSILON):
            width, height = dy, dx
        elif rotation is not None and (explicit_rotation or min(rotation, 180 - rotation) <= EXPORT_EPSILON):
            # Oblique pads use local dimensions only when the drawing also checks their angle.
            width, height = dx, dy
        roundness = _xml_number(pad, 'roundness', 0)
        radius = round(min(dx, dy) * roundness / 200, 9) if dx and dy and roundness is not None and 0 <= roundness <= 100 else None
        dimensions.update(width_mm=width, height_mm=height, layer=_xml_number(pad, 'layer', positive=True), rotation_deg=rotation,
                          roundness_pct=roundness, corner_radius_mm=radius)
    else:
        shape = pad.get('shape', 'round').lower()
        slot = shape == 'slot' or any(key.lower() == 'slotlength' for key in pad.attrib)
        dimensions.update(drill_mm=None if slot else _xml_number(pad, 'drill', positive=True),
                          diameter_mm=_xml_number(pad, 'diameter', positive=True)
                          if shape in ('round', 'square', 'octagon') and not slot else None,
                          shape=shape)
        if slot:
            try:
                plated = Pad.from_xml(pad)
                plated.require_supported_geometry('package')
                dimensions.update(drill_mm=plated.drill, diameter_mm=plated.diameter,
                                  slot_length_mm=plated.slot_length,
                                  rotation_deg=None if turn is None else (plated.rot - turn * 90) % 180)
            except ValueError:
                pass  # Keep the malformed slot dimensions unknown.
    return dimensions


def compare(root, ref, evidence, actual_sha256, *, identity=None, measure_draft=False):
    """Return individually sourced findings for a placed reference and its drawing."""
    identity = evidence if identity is None else identity
    binding = identity.get('land_pattern_profile') if 'land_pattern' not in evidence else None
    standard = land_pattern_profiles.resolve(binding)
    if binding is not None and standard is None:
        return [finding('land_pattern.profile', 'unknown', 'Known profile and exact MPN/package source required', refs=[ref])]
    pattern = standard if standard is not None else evidence.get('land_pattern')
    if not isinstance(pattern, dict):
        return [finding('land_pattern.evidence', 'unknown', 'No reviewed land pattern supplied', refs=[ref])]
    source = pattern if 'source' in pattern else evidence
    pages = pattern.get('pages')
    expected = {key: identity.get(key) for key in ('mpn', 'package')}
    citation = [{**{key: source.get(key) for key in ('source', 'revision', 'sha256')}, 'pages': pages, **expected}]
    if standard is not None:
        citation[0].update(profile=binding['id'], package_source=binding['package_source'])
    out = []

    def add(field, status, observed=None, expected=None, pad=None):
        refs = [ref] if pad is None else [ref, pad]
        out.append(finding(f'land_pattern.{field}', status, observed, expected, refs, citation))

    if standard is None:
        evidence_identity = {key: evidence.get(key) for key in expected}
        if not all(isinstance(value, str) and value.strip() for value in [*expected.values(), *evidence_identity.values()]):
            add('identity', 'unknown', evidence_identity, expected)
            return out
        if evidence_identity['mpn'] != expected['mpn'] or (
                evidence_identity['package'].casefold() != expected['package'].casefold()):
            add('identity', 'fail', evidence_identity, expected)
            return out
        approval = review_status(evidence)
        if approval != 'approved':
            add('review', 'fail' if approval == 'rejected' else 'unknown', approval, 'approved')
            if not measure_draft or approval == 'rejected':
                return out
        if (not source.get('source') or not source.get('revision') or not isinstance(pages, list)
                or not pages or any(type(page) is not int or page < 1 for page in pages) or not actual_sha256):
            add('source', 'unknown', 'Drawing, revision, pages or local source bytes unavailable')
            return out
        if actual_sha256 != source.get('sha256'):
            add('source', 'fail', actual_sha256, source.get('sha256'))
            return out

    board = root.find('./drawing/board') if root is not None else None
    elements = [el for el in board.findall('./elements/element') if el.get('name') == ref] if board is not None else []
    if len(elements) != 1:
        add('footprint', 'unknown', 'Exactly one PCB placement must be available')
        return out
    element = elements[0]
    attrs = {a.get('name'): a.get('value') for a in element.findall('attribute')}
    actual = {'mpn': attrs.get('MPN') or attrs.get('MP'), 'package': element.get('package')}
    if not all(actual.values()) or not all(isinstance(value, str) and value.strip() for value in expected.values()):
        add('identity', 'unknown', actual, expected)
        return out
    if actual['mpn'] != expected['mpn'] or actual['package'].casefold() != expected['package'].casefold():
        add('identity', 'fail', actual, expected)
        return out
    package = _package(board, element)
    if package is None:
        add('footprint', 'unknown', 'The placed package is absent or ambiguous in the PCB export')
        return out

    rows = pattern.get('pads')
    if not isinstance(rows, dict) or not rows or any(not isinstance(row, dict) for row in rows.values()):
        add('evidence', 'unknown', 'Expected pad inventory and dimensions unavailable')
        return out
    wanted = {name.casefold(): (name, row) for name, row in rows.items()}
    pads = [p for p in package if p.tag in ('pad', 'smd')]
    by_name = {p.get('name', '').casefold(): p for p in pads}
    if '' in by_name or '' in wanted or len(by_name) != len(pads) or len(wanted) != len(rows):
        add('pad', 'unknown', 'Blank or duplicate pad names prevent a unique comparison')
        return out
    anchor_name = pattern.get('anchor_pad')
    anchor = by_name.get(anchor_name.casefold()) if isinstance(anchor_name, str) else None
    turn = _turn(pattern, by_name, anchor)
    measured = {}

    for name in sorted(wanted.keys() | by_name.keys()):
        if name not in wanted or name not in by_name:
            pad_name = wanted[name][0] if name in wanted else by_name[name].get('name')
            add('pad', 'fail', name in by_name, name in wanted, pad=pad_name)
            continue
        pad_name, limits = wanted[name]
        pad = by_name[name]
        kind = limits.get('kind')
        if kind == 'smd':
            limits = {'layer': 1, **limits}
        add('kind', 'unknown' if kind not in ('pad', 'smd') else 'pass' if kind == pad.tag else 'fail',
            pad.tag, kind, pad_name)
        dimensions = measured[name] = _pad_dimensions(pad, anchor, turn, explicit_rotation='rotation_deg' in limits)
        fields = dimensions.keys() | limits.keys()
        for field in sorted(fields - {'kind'}):
            if (field in ('roundness_pct', 'rotation_deg', 'corner_radius_mm', 'layer') and field not in limits
                    and not (field == 'rotation_deg' and dimensions.get('shape') == 'slot')):
                continue
            observed, expected = dimensions.get(field), limits.get(field)
            if field == 'shape':
                status = 'unknown' if not expected else 'pass' if observed == expected else 'fail'
            else:
                minimum = None if field in ('x_mm', 'y_mm') else 0
                resolution = 0
                if field == 'corner_radius_mm' and observed is not None and _number(expected) is not None:
                    # Fusion stores roundness in whole percent of the maximum radius.
                    largest_radius = min(float(pad.attrib['dx']), float(pad.attrib['dy'])) / 2
                    if expected <= largest_radius and dimensions['roundness_pct'].is_integer():
                        resolution = largest_radius / 100
                status, expected = _measurement(observed, expected, minimum=minimum, resolution=resolution)
            add(field, status, observed, expected, pad_name)

    if 'gap_mm' in pattern:
        gap = None
        if len(measured) == len(pads) == 2 and all(
                p.get('rotation_deg') in (0, 90) and None not in (p['x_mm'], p['y_mm'], p['width_mm'], p['height_mm'])
                for p in measured.values()):
            a, b = measured.values()
            if a['layer'] == b['layer']:
                if a['y_mm'] == b['y_mm']:
                    gap = abs(a['x_mm'] - b['x_mm']) - (a['width_mm'] + b['width_mm']) / 2
                elif a['x_mm'] == b['x_mm']:
                    gap = abs(a['y_mm'] - b['y_mm']) - (a['height_mm'] + b['height_mm']) / 2
        if gap is not None:
            gap = round(gap, 9)
        status, expected = _measurement(gap, pattern['gap_mm'], minimum=0)
        add('gap_mm', status, gap, expected)
    if any(pad.tag == 'smd' for pad in pads):
        add('paste', 'unknown', 'Effective paste apertures require paste-layer verification', pattern.get('paste'))
    add('mask', 'unknown', 'Effective mask openings require mask-layer verification', pattern.get('mask'))
    if standard is None or not pattern.get('nonpolar'):
        add('pin_1_marker', 'unknown', 'The pin 1 mark requires visual verification', pattern.get('pin_1_marker'))
    if (pattern.get('mounting_holes') is not None or package.find('hole') is not None
            or any(node.get('layer') == '46' for node in package)):
        add('mounting_holes', 'unknown', 'Unplated holes and milling require drawing and drill verification',
            pattern.get('mounting_holes'))
    if any(node.tag not in ('smd', 'pad') and node.get('layer') in ('1', '16') for node in package):
        add('custom_copper', 'unknown', 'Free-form package copper requires artwork verification')
    return out
