"""Geometry-only edits to an EAGLE library and checks against its complete pinout."""
from copy import deepcopy
from itertools import combinations
import math
import xml.etree.ElementTree as ET

from . import footprints, land_pattern, pin_evidence as pins, placement_check
from .compiler.libraries import _exact, _named, _resolve_device
from .compiler.model import _identifier, _list, _number, _object, _validate_source_xml
from .eagle import Pad, parse_rot


_FIELDS = {
    'smd': 'x y dx dy layer rot roundness stop cream thermals',
    'pad': 'x y drill diameter shape slotLength rot stop thermals',
    'hole': 'x y drill',
    'wire': 'x1 y1 x2 y2 width layer curve',
    'rectangle': 'x1 y1 x2 y2 layer rot',
    'circle': 'x y radius width layer',
    'polygon': 'width layer vertices',
}
_LAYERS = {21, 22, 29, 30, 31, 32, 39, 40, 41, 42, 43, 46, 51, 52}
_MANUAL = {'land_pattern.paste', 'land_pattern.mask', 'land_pattern.pin_1_marker',
           'land_pattern.mounting_holes'}


def read_library(raw):
    _validate_source_xml(raw, 'footprint library')
    tree = ET.fromstring(raw, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True)))
    if tree.tag != 'eagle' or len(tree.findall('./drawing/library')) != 1:
        raise ValueError('Expected one EAGLE XML library')
    return tree


def packages(root):
    return _named(root.findall('./drawing/library/packages/package'), 'package', 'library')


def _devices(root, package):
    library = root.find('./drawing/library')
    for name, ds in _named(library.findall('./devicesets/deviceset'), 'deviceset', 'library').items():
        for key, device in _named(ds.findall('./devices/device'), 'device', name, unnamed=True).items():
            if device.get('package', '').casefold() == package.casefold():
                if device.get('package') != package:
                    raise ValueError(f'Package spelling differs for {name}/{key}')
                yield ds, device


def _mpns(device):
    return sorted({a.get('value') for a in device.findall('./technologies/technology/attribute')
                   if a.get('name', '').upper() in ('MP', 'MPN') and a.get('value')})


def inspect(root, package):
    available = packages(root)
    if not package:
        return {'packages': sorted(available)}
    target = _exact(available, package, 'package', 'library')
    objects, pads = [], []
    for node in target:
        if not isinstance(node.tag, str):
            continue
        row = {'index': len(objects), 'kind': node.tag, **node.attrib}
        if node.tag in ('smd', 'pad'):
            for field in ('x', 'y', 'dx', 'dy', 'diameter', 'drill', 'slotLength', 'roundness'):
                if field in row:
                    row[field] = float(row[field])
            pads.append(row)
        if node.tag == 'polygon':
            row['vertices'] = [v.attrib for v in node.findall('vertex')]
        objects.append(row)
    devices = [{'deviceset': ds.get('name'), 'device': d.get('name', ''), 'mpns': _mpns(d),
                'connects': [c.attrib for c in d.findall('./connects/connect')]}
               for ds, d in _devices(root, package)]
    return {'package': package, 'pads': pads, 'objects': objects, 'devices': devices}


def _unmanaged_copy(source):
    node = deepcopy(source)
    for attr in list(node.attrib):
        if attr.endswith('urn') or attr in ('library_version', 'locally_modified'):
            del node.attrib[attr]
    return node


def _copy_package(root, source, name):
    _identifier(name, 'new_package')
    package = _unmanaged_copy(source)
    package.set('name', name)
    root.find('./drawing/library/packages').append(package)
    packages(root)  # Reject name collisions before applying any geometry edits.
    return package


def _variant(root, source, variant):
    _object(variant, 'variant', 'deviceset device new_package new_device')
    _identifier(variant['new_device'], 'new_device')
    matches = [(ds, dev) for ds, dev in _devices(root, source.get('name'))
               if (ds.get('name'), dev.get('name', '')) == (variant['deviceset'], variant['device'])]
    if len(matches) != 1:
        raise ValueError('Expected one exact source device for the variant')
    ds, device = matches[0]
    clone = _unmanaged_copy(device)
    package = _copy_package(root, source, variant['new_package'])
    for link in clone.findall('package3dinstances'):
        clone.remove(link)
    clone.attrib.update(name=variant['new_device'], package=variant['new_package'])
    ds.find('devices').append(clone)
    return package


def mm(value):
    _number(value, 'dimension')
    if abs(value) > 10000:
        raise ValueError('Footprint dimension outside supported range')
    return f'{value:.6f}'.rstrip('0').rstrip('.') if round(value, 6) else '0'


def _set(node, attrs):
    tag = node.tag
    if tag not in _FIELDS or not attrs or attrs.keys() - set(_FIELDS[tag].split()):
        raise ValueError(f'Unsupported or empty {tag} edit')
    for key, value in attrs.items():
        if key in ('stop', 'cream', 'thermals'):
            if value not in ('yes', 'no'):
                raise ValueError(f'{key} must be yes or no')
        elif key == 'shape':
            if value not in ('round', 'square', 'octagon', 'slot'):
                raise ValueError('Unsupported drilled pad shape')
            if value != 'slot' and 'slotLength' not in attrs:
                node.attrib.pop('slotLength', None)
        elif key == 'rot':
            value = 'R' + mm(value)
        elif key == 'layer':
            if type(value) is not int or value not in ({1, 16} if tag == 'smd' else _LAYERS):
                raise ValueError(f'Unsupported layer for {tag}')
            value = str(value)
        elif key == 'vertices':
            if len(node) and any(v.tag != 'vertex' or 'curve' in v.attrib for v in node):
                raise ValueError('Cannot replace curved or annotated polygon vertices')
            del node[:]
            for vertex in _list(value, 'vertices', minimum=3):
                if not isinstance(vertex, list) or len(vertex) != 2:
                    raise ValueError('Polygon vertices must be [x, y] pairs')
                ET.SubElement(node, 'vertex', x=mm(vertex[0]), y=mm(vertex[1]))
            continue
        else:
            value = mm(value)
        node.set(key, value)


def apply_changes(package, changes):
    original = [node for node in package if isinstance(node.tag, str)]
    for change in _list(changes, 'changes'):
        if not isinstance(change, dict) or len(change.keys() & {'pad', 'index', 'add'}) != 1:
            raise ValueError('Each change needs exactly one of pad, index or add')
        attrs = change.copy()
        if 'add' in attrs:
            tag = attrs.pop('add')
            if not isinstance(tag, str) or tag not in _FIELDS:
                raise ValueError('Unsupported package object')
            node = ET.SubElement(package, tag)
            if tag in ('smd', 'pad'):
                name = attrs.pop('name', None)
                _identifier(name, 'pad')
                node.set('name', name)
        elif 'pad' in attrs:
            name = attrs.pop('pad')
            pads = _named([p for p in package if p.tag in ('pad', 'smd')], 'pad', package.get('name'))
            if not isinstance(name, str) or name not in pads:
                raise ValueError(f'Unknown pad {name!r}')
            node = pads[name]
        else:
            index = attrs.pop('index')
            if type(index) is not int or not 0 <= index < len(original) or original[index] not in package:
                raise ValueError('Invalid original package object index')
            node = original[index]
        if attrs.get('remove') is True and len(attrs) == 1 and node.tag in _FIELDS and node.tag not in ('pad', 'smd'):
            package.remove(node)
        else:
            _set(node, attrs)
            _check_object(node)


def edit(root, package, changes, variant, new_part, evidence):
    target = _exact(packages(root), package, 'package', 'library')
    old = deepcopy(target)
    if new_part is not None:
        from .footprint_generator import add_device
        _object(new_part, 'new_part', 'deviceset prefix')
        if variant is not None or not evidence:
            raise ValueError('new_part requires evidence and cannot reuse a variant')
        target = _copy_package(root, target, evidence['package'])
        add_device(root.find('./drawing/library'), evidence, **new_part)
    elif variant is not None:
        target = _variant(root, target, variant)
    apply_changes(target, changes)
    return target, old


def _check_segment(a, b, curve):
    if a == b or not abs(curve) < 360:
        raise ValueError('Require distinct endpoints and a curve below 360 degrees')
    # Bound the arc bulge before flattening a near-complete turn into line segments.
    if math.dist(a, b) * math.tan(math.radians(abs(curve)) / 4) / 2 > 10000:
        raise ValueError('Arc outside supported footprint range')


def _check_object(node):
    tag = node.tag
    if tag not in _FIELDS:
        return
    required = {'smd': 'x y dx dy layer', 'pad': 'x y drill diameter', 'hole': 'x y drill',
                'wire': 'x1 y1 x2 y2 width layer', 'rectangle': 'x1 y1 x2 y2 layer',
                'circle': 'x y radius width layer', 'polygon': 'width layer'}
    for key in required[tag].split():
        if key not in node.attrib:
            raise ValueError(f'Missing {tag} {key}')
        value = float(node.attrib[key])
        if not math.isfinite(value) or abs(value) > 10000 or (
                key in ('drill', 'diameter', 'dx', 'dy', 'radius', 'layer') and value <= 0
                or key == 'width' and value < 0):
            raise ValueError(f'Invalid {tag} {key}')
    angle, mirror = parse_rot(node.get('rot'))
    if not math.isfinite(angle) or mirror:
        raise ValueError(f'Unsupported {tag} rotation')
    if tag == 'smd' and (node.get('layer') not in ('1', '16') or float(node.get('roundness', 0)) not in range(101)):
        raise ValueError('Invalid SMD layer or roundness')
    if tag == 'pad' and (float(node.get('drill')) >= float(node.get('diameter'))
                         or node.get('shape', 'round') not in ('round', 'square', 'octagon', 'slot')):
        raise ValueError('Require explicit positive annular ring and supported pad shape')
    if tag == 'pad':
        pad = Pad.from_xml(node)
        pad.require_supported_geometry('package')
        if pad.slot_length is not None:
            mm(pad.slot_length)
    if tag == 'rectangle' and any(float(node.get(k + '1')) == float(node.get(k + '2')) for k in 'xy'):
        raise ValueError('Empty rectangle')
    if tag == 'wire':
        _check_segment((float(node.get('x1')), float(node.get('y1'))),
                       (float(node.get('x2')), float(node.get('y2'))), float(node.get('curve', 0)))
    if tag == 'polygon':
        vertices = node.findall('vertex')
        pts = [(float(v.attrib['x']), float(v.attrib['y'])) for v in vertices]
        if len(pts) < 3 or not all(abs(n) <= 10000 for p in pts for n in p) or not footprints.area(pts):
            raise ValueError('Invalid polygon')
        for vertex, a, b in zip(vertices, pts, pts[1:] + pts[:1]):
            _check_segment(a, b, float(vertex.get('curve', 0)))


def _fixture(package, mpn):
    # At the package origin with no board-dependent annular ring expansion.
    root = ET.fromstring('<eagle><drawing><board><plain/><libraries><library name="local"><packages/>'
                         '</library></libraries><elements><element name="P1" library="local" x="0" y="0"/>'
                         '</elements><designrules><param name="rvPadTop" value="0"/></designrules></board></drawing></eagle>')
    root.find('.//packages').append(package)
    element = root.find('.//element')
    element.set('package', package.get('name'))
    ET.SubElement(element, 'attribute', name='MPN', value=mpn)
    return root


def geometry(package):
    for node in package:
        _check_object(node)
    fixture = _fixture(package, '')
    shapes = placement_check.pads(fixture)
    if not shapes:
        raise ValueError('No electrical pads')
    _named([p for p in package if p.tag in ('pad', 'smd')], 'pad', package.get('name'))
    return shapes


def _mapping(root, target, evidence, source_hash):
    name = target.get('name')
    symbols = _named(root.findall('./drawing/library/symbols/symbol'), 'symbol', name)
    devices = list(_devices(root, name))
    if not devices:
        yield pins.finding('device_mapping', 'unknown', 'No device uses the package')
    for ds, device in devices:
        ds_name, variant = ds.get('name'), device.get('name', '')
        gates, context = ds.findall('./gates/gate'), f'{ds_name}/{variant}'
        if not gates:
            raise ValueError(f'No symbol for {context}')
        _resolve_device(ds, device, symbols, {name: target}, context)
        part = pins.library_part(root, ds_name, variant, evidence.get('part_id'))
        terminals = part['symbol']['pins']
        pads = [pin['pad'].split() for pin in terminals]
        connected = sorted(pad for group in pads for pad in group)
        physical = sorted(p.get('name') for p in target if p.tag in ('pad', 'smd'))
        if connected != physical or any(len(group) != 1 for group in pads):
            yield pins.finding('terminal_mapping', 'fail', connected, physical, [context])
        if evidence:
            mpns = _mpns(device)
            if mpns and mpns != [evidence.get('mpn')]:
                yield pins.finding('device_mpn', 'fail', mpns, evidence.get('mpn'), [context])
            # Generic packages without an ordering code are checked for the supplied MPN only.
            part['attributes']['MPN'] = mpns[0] if mpns else evidence.get('mpn')
            yield from pins.validate_pin_evidence(part, evidence, source_hash)


def validate(root, target, evidence, source_hash, drawing_hash):
    shapes = geometry(target)
    findings = list(_mapping(root, target, evidence, source_hash))
    for a, b in combinations(shapes, 2):
        if (a.sides & b.sides and a.bbox[0] <= b.bbox[2] and b.bbox[0] <= a.bbox[2]
                and a.bbox[1] <= b.bbox[3] and b.bbox[1] <= a.bbox[3]
                and footprints.separation(a.poly, b.poly) <= 1e-8):
            findings.append(pins.finding('pad_overlap', 'fail', [a.name, b.name]))
    holes = [(float(h.get('x')), float(h.get('y')), float(h.get('drill')) / 2) for h in target.findall('hole')]
    for (x, y, r), (u, v, s) in combinations(holes, 2):
        if math.hypot(x - u, y - v) <= r + s + 1e-8:
            findings.append(pins.finding('hole_overlap', 'fail', [[x, y], [u, v]]))
    for x, y, radius in holes:
        circle = placement_check._circle(x, y, radius)
        for pad in shapes:
            if footprints.separation(circle, pad.poly) <= 1e-8:
                findings.append(pins.finding('hole_overlap', 'fail', pad.name))
    fixture = _fixture(target, evidence.get('mpn', ''))
    for hit in placement_check.silk_on_pads(placement_check.silk_shapes(fixture), shapes):
        findings.append(pins.finding('silk_overlap', 'fail', hit))
    courtyards = footprints.courtyards(fixture).values()
    drawn = {footprints.COURTYARD[n.get('layer')] for n in target if n.get('layer') in footprints.COURTYARD}
    for side in sorted(drawn - {c.side for c in courtyards}):
        findings.append(pins.finding('courtyard_shape', 'unknown', side))
    for courtyard in courtyards:
        if not courtyard.exact:
            findings.append(pins.finding('courtyard_shape', 'unknown', courtyard.side))
        for pad in shapes:
            if courtyard.side in pad.sides and not any(
                    footprints.contains(poly, pad.poly) for poly in courtyard.polygons):
                findings.append(pins.finding('courtyard_bounds', 'fail', pad.name))
    if evidence:
        for row in evidence.get('pins', []):
            nc = row.get('intent') in ('nc', 'dnc')
            if (not row.get('pin') or not row.get('gate') or
                    (row['intent'] != 'reserved' and nc != (row['direction'] == 'nc')) or
                    (row['intent'] in ('nc', 'dnc', 'reserved') and row.get('net'))):
                findings.append(pins.finding('terminal_intent', 'fail', row))
        findings.extend(land_pattern.compare(fixture, 'P1', evidence, drawing_hash,
                                             identity={**evidence, 'package': target.get('name')}, measure_draft=True))
    else:
        findings.append(pins.finding('datasheet', 'unknown', 'Supply exact pin and land-pattern evidence'))
    manual = sorted({f['rule_id'] for f in findings if f['status'] == 'unknown' and f['rule_id'] in _MANUAL})
    issues = [f for f in findings if f['status'] != 'pass']
    for issue in issues:
        if issue['rule_id'] in manual:
            issue['severity'] = 'warning'
    return {'exportable': all(f['severity'] == 'warning' for f in issues), 'manual_checks': manual,
            'findings': issues, 'checks_passed': len(findings) - len(issues),
            'native_model_link': 'unverified', 'manufacturing_verified': False}, shapes
