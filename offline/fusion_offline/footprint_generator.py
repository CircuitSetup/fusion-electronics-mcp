"""Dimension-driven top-view land patterns and fully mapped EAGLE devices."""
import xml.etree.ElementTree as ET

from .compiler.model import _identifier, _list, _number, _object, _text
from .footprint_editor import apply_changes, mm
from .symbols import box_pins


PROLOG = b'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE eagle SYSTEM "eagle.dtd">\n'
_LAYERS = {1: 'Top', 16: 'Bottom', 17: 'Pads', 21: 'tPlace', 22: 'bPlace', 25: 'tNames',
           27: 'tValues', 29: 'tStop', 30: 'bStop', 31: 'tCream', 32: 'bCream',
           39: 'tKeepout', 40: 'bKeepout', 41: 'tRestrict', 42: 'bRestrict', 43: 'vRestrict',
           44: 'Drills', 45: 'Holes', 46: 'Milling', 51: 'tDocu', 52: 'bDocu',
           93: 'Pins', 94: 'Symbols', 95: 'Names', 96: 'Values'}


def _positive(values, *fields):
    for field in fields:
        value = values.get(field)
        count = field in ('pins', 'pins_x', 'pins_y', 'columns', 'rows')
        _number(value, field, integer=count)
        if not 0 < value <= (512 if count else 10000):
            raise ValueError(f'Invalid {field}')


def _positions(count, pitch):
    return [(index - (count - 1)/2) * pitch for index in range(count)]


def _perimeter(family, d):
    if family == 'passive':
        _positive(d, 'dx', 'dy', 'gap')
        return [(x, 0, d['dx'], d['dy']) for x in _positions(2, d['dx'] + d['gap'])]
    if family == 'connector':
        _positive(d, 'rows', 'columns', 'pitch')
        if d['rows'] * d['columns'] > 512:
            raise ValueError('At most 512 connector terminals')
        if d['rows'] > 1 or 'row_pitch' in d:
            _positive(d, 'row_pitch')
        if 'drill' in d or 'diameter' in d:
            _positive(d, 'drill', 'diameter')
            if 'dx' in d or 'dy' in d or type(d.get('square_first', False)) is not bool:
                raise ValueError('Use either drilled or SMD connector geometry')
        else:
            _positive(d, 'dx', 'dy')
            if 'square_first' in d:
                raise ValueError('square_first requires drilled pads')
        return [(x, -y, d.get('dx'), d.get('dy')) for y in _positions(d['rows'], d.get('row_pitch', 0))
                for x in _positions(d['columns'], d['pitch'])]

    _positive(d, 'pitch', 'span_x', 'length', 'width')
    pitch, x, length, width = d['pitch'], d['span_x']/2, d['length'], d['width']
    if family in ('soic', 'sot'):
        _positive(d, 'pins')
        count = d['pins']
        if (family == 'soic' and (count < 4 or count % 2)) or (family == 'sot' and count not in (3, 5, 6, 8)):
            raise ValueError('Expected even SOIC pin count or 3/5/6/8 SOT terminals')
        left = _positions((count+1)//2, 2*pitch if count == 3 else pitch)
        right = _positions(count//2, 2*pitch if count == 5 else pitch)
        return [(-x, -y, length, width) for y in left] + [(x, y, length, width) for y in right]
    _positive(d, 'pins_x', 'pins_y', 'span_y')
    y = d['span_y']/2
    horizontal, vertical = _positions(d['pins_x'], pitch), _positions(d['pins_y'], pitch)
    return ([(-x, -v, length, width) for v in vertical] + [(u, -y, width, length) for u in horizontal]
            + [(x, v, length, width) for v in vertical] + [(-u, y, width, length) for u in horizontal])


def _exposed(package, ep):
    _object(ep, 'exposed', 'name dx dy', 'paste')
    _positive(ep, 'dx', 'dy')
    smd = dict(add='smd', name=ep['name'], x=0, y=0, dx=ep['dx'], dy=ep['dy'], layer=1)
    if 'paste' not in ep:
        apply_changes(package, [smd])
        return
    paste = ep['paste']
    _object(paste, 'paste', 'rows columns dx dy gap')
    _positive(paste, 'rows', 'columns', 'dx', 'dy', 'gap')
    if paste['rows'] * paste['columns'] > 512:
        raise ValueError('Too many exposed-pad paste apertures')
    apply_changes(package, [dict(smd, cream='no')])
    w, h = paste['dx'], paste['dy']
    for x in _positions(paste['columns'], w + paste['gap']):
        for y in _positions(paste['rows'], h + paste['gap']):
            if abs(x)*2 + w > ep['dx'] + 1e-9 or abs(y)*2 + h > ep['dy'] + 1e-9:
                raise ValueError('Paste window extends outside the exposed pad')
            apply_changes(package, [dict(add='rectangle', layer=31, x1=x-w/2, y1=y-h/2, x2=x+w/2, y2=y+h/2)])


def _box(parent, width, height, layer, stroke):
    x, y = width/2, height/2
    points = [(-x, y), (x, y), (x, -y), (-x, -y)]
    for a, b in zip(points, points[1:] + points[:1]):
        ET.SubElement(parent, 'wire', x1=mm(a[0]), y1=mm(a[1]), x2=mm(b[0]), y2=mm(b[1]),
                      width=mm(stroke), layer=str(layer))


def _pattern(package, family, d):
    fields = {'passive': 'dx dy gap', 'connector': 'rows columns pitch', 'sot': 'pins pitch span_x length width',
              'soic': 'pins pitch span_x length width', 'qfn': 'pins_x pins_y pitch span_x span_y length width',
              'qfp': 'pins_x pins_y pitch span_x span_y length width'}
    if family not in fields:
        raise ValueError(f'Expected one of {list(fields)}')
    optional = 'names pin1 body courtyard roundness'
    if family == 'connector':
        optional += ' row_pitch drill diameter dx dy square_first'
    elif family != 'passive':
        optional += ' exposed'
    _object(d, family, fields[family], optional)
    positions = _perimeter(family, d)
    names = d.get('names', [str(n+1) for n in range(len(positions))])
    if not isinstance(names, list) or len(names) != len(positions):
        raise ValueError('Supply one pad name per perimeter terminal')
    for i, (name, (x, y, dx, dy)) in enumerate(zip(names, positions)):
        if 'drill' in d:
            if 'roundness' in d:
                raise ValueError('roundness requires SMD pads')
            pad = dict(add='pad', name=name, x=x, y=y, drill=d['drill'], diameter=d['diameter'],
                       shape='square' if i == 0 and d.get('square_first') else 'round')
        else:
            pad = dict(add='smd', name=name, x=x, y=y, dx=dx, dy=dy, layer=1, roundness=d.get('roundness', 0))
        apply_changes(package, [pad])
    if 'exposed' in d:
        _exposed(package, d['exposed'])
    for key, layer in [('body', 51), ('courtyard', 39)]:
        if key in d:
            size = _list(d[key], key, 2)
            if len(size) != 2 or any(float(mm(n)) <= 0 for n in size):
                raise ValueError(f'{key} requires positive [width, height]')
            _box(package, *size, layer, .05)
    if 'pin1' in d:
        x, y, radius = _list(d['pin1'], 'pin1', 3)
        apply_changes(package, [dict(add='circle', x=x, y=y, radius=radius, width=0, layer=21)])


def _symbol(name, prefix, terminals):
    from fusion_mcp import std_symbols
    for i, terminal in enumerate(terminals):
        terminal['side'] = 'left' if i < (len(terminals)+1)//2 else 'right'
    style = std_symbols.infer_style({'prefix': prefix, 'symbol': {'pins': terminals}})
    if style and all(t['direction'] == 'pas' for t in terminals):
        a, b = std_symbols.pin_order(style, terminals)
        sym = std_symbols.art_symbol(style, a['name'], b['name'])
        sym.set('name', name)
        return sym
    sym = ET.Element('symbol', name=name)
    height, positions = box_pins({'pins': terminals})
    _box(sym, 10.16, 2*height, 94, .254)
    for t, x, y, rot in positions:
        ET.SubElement(sym, 'pin', name=t['name'], x=mm(x), y=mm(y), length='short', rot=f'R{rot}',
                      direction=t['direction'])
    ET.SubElement(sym, 'text', x='-5.08', y=mm(height+.5), size='1.778', layer='95').text = '>NAME'
    ET.SubElement(sym, 'text', x='-5.08', y=mm(-height-2.3), size='1.778', layer='96').text = '>VALUE'
    return sym


def create(family, dimensions, evidence, deviceset, prefix, changes):
    _identifier(evidence['package'], 'package')
    _list(changes, 'changes')
    root = ET.Element('eagle', version='9.7.0')
    drawing = ET.SubElement(root, 'drawing')
    layers = ET.SubElement(drawing, 'layers')
    for n, name in _LAYERS.items():
        ET.SubElement(layers, 'layer', number=str(n), name=name, color='4' if n == 1 else '7',
                      fill='1', visible='yes', active='yes')
    lib = ET.SubElement(drawing, 'library')
    package = ET.SubElement(ET.SubElement(lib, 'packages'), 'package', name=evidence['package'])
    _pattern(package, family, dimensions)
    if 'exposed' in dimensions:
        ep = dimensions['exposed']
        if not any(p['pad'] == ep['name'] and p['intent'] == 'exposed_pad' for p in evidence['pins']):
            raise ValueError('The centre pad requires exposed_pad pin evidence')
        if 'paste' in ep:
            fixed = [i for i, node in enumerate(package) if node.get('name') == ep['name'] or node.get('layer') == '31']
            for change in changes:
                if isinstance(change, dict) and (change.get('index') in fixed or change.get('pad') == ep['name']
                                                 or change.get('layer') == 31):
                    raise ValueError('Adjust the exposed pad and its paste windows through dimensions')
    apply_changes(package, changes)
    add_device(lib, evidence, deviceset, prefix)
    ET.indent(root)
    return root, package


def add_device(lib, evidence, deviceset, prefix):
    _identifier(deviceset, 'deviceset')
    _identifier(prefix, 'prefix')
    _text(evidence['mpn'], 'mpn')
    symbols = lib.find('symbols')
    if symbols is None:
        symbols = ET.SubElement(lib, 'symbols')
    sets = lib.find('devicesets')
    if sets is None:
        sets = ET.SubElement(lib, 'devicesets')
    ds = ET.SubElement(sets, 'deviceset', name=deviceset, prefix=prefix)
    gates = ET.SubElement(ds, 'gates')
    device = ET.SubElement(ET.SubElement(ds, 'devices'), 'device', name='', package=evidence['package'])
    connects = ET.SubElement(device, 'connects')
    units = {}
    for row in _list(evidence['pins'], 'pins', 1):
        for key in ('pin', 'pad', 'gate'):
            _identifier(row[key], key)
        if row['direction'] not in ('pas', 'in', 'out', 'io', 'oc', 'pwr', 'nc', 'hiz', 'sup'):
            raise ValueError('Invalid pin direction')
        units.setdefault(row['gate'], []).append({'name': row['pin'], 'direction': row['direction']})
        ET.SubElement(connects, 'connect', gate=row['gate'], pin=row['pin'], pad=row['pad'])
    for gate, terminals in units.items():
        name = deviceset if len(units) == 1 else f'{deviceset}_{gate}'
        symbols.append(_symbol(name, prefix, terminals))
        ET.SubElement(gates, 'gate', name=gate, x='0', y='0', symbol=name)
    tech = ET.SubElement(ET.SubElement(device, 'technologies'), 'technology', name='')
    ET.SubElement(tech, 'attribute', name='MPN', value=evidence['mpn'], constant='no')
