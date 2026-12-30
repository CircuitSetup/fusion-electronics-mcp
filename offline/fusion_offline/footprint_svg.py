"""Top-view library artwork and measurements in millimetres."""
import math
import xml.etree.ElementTree as ET

from .compiler.board_svg import _Drawing, _float, _node, _number, _point, _polygon_points, _title
from .footprint_editor import geometry
from .footprints import _rect_corners, gap
from .eagle import parse_rot


def _bounds(pads):
    return (min(p.bbox[0] for p in pads), min(p.bbox[1] for p in pads),
            max(p.bbox[2] for p in pads), max(p.bbox[3] for p in pads))


def dimensions(pads):
    l, b, r, t = _bounds(pads)
    result = {'width_mm': round(r - l, 6), 'height_mm': round(t - b, 6)}
    if len(pads) > 1:
        a, b = pads[:2]
        result.update(pair=[a.name, b.name], pitch_mm=round(math.hypot(a.x - b.x, a.y - b.y), 6),
                      gap_mm=round(gap(a.poly, b.poly), 6) if a.sides & b.sides else None)
    return result


def _artwork(drawing, group, package, *, outlines):
    for node in package:
        layer = node.get('layer')
        if (layer in ('51', '52', '39', '40')) != outlines:
            continue
        color = {'21': '#155c53', '22': '#155c53', '31': '#b47b19', '32': '#b47b19',
                 '51': '#687780', '52': '#687780', '46': '#953555'}.get(layer, '#7051a0')
        w = _float(node, 'width')
        attrs = {'stroke': color, 'stroke-width': w, 'data-layer': layer,
                 'fill': 'none', 'stroke-linecap': 'round'}
        if node.tag == 'wire':
            drawing.wire(group, node, **attrs)
        elif node.tag == 'circle':
            if not w:
                attrs['fill'] = color
            drawing.circle(group, _point(node), _float(node, 'radius'), **attrs)
        elif node.tag in ('polygon', 'rectangle'):
            points = _polygon_points(node) if node.tag == 'polygon' else [(*p, 0) for p in _rect_corners(node)]
            drawing.path(group, points, closed=True, **{**attrs, 'fill': color, 'fill-opacity': .33})
        elif node.tag == 'hole':
            drawing.circle(group, _point(node), _float(node, 'drill') / 2, fill='#304456')


def _pads(group, package, pads, original=False):
    definitions = {p.get('name'): p for p in package if p.tag in ('pad', 'smd')}
    for p in pads:
        node = definitions[p.name]
        item = _node(group, 'g', transform=f'translate({p.x} {-p.y})', **{'data-pad': p.name})
        _title(item, f'{p.name}   X {_number(p.x)}   Y {_number(p.y)} mm')
        if not original:
            item.set('fill', '#eab354' if 'top' in p.sides else '#a1c8ed')
        if p.smd:
            dx, dy = _float(node, 'dx'), _float(node, 'dy')
            _node(item, 'rect', x=-dx/2, y=-dy/2, width=dx, height=dy,
                  rx=min(dx, dy)*_float(node, 'roundness')/200,
                  transform=f'rotate({-parse_rot(node.get("rot"))[0]})')
        else:
            if node.get('shape', 'round') == 'round':
                _node(item, 'circle', r=p.size/2)
            else:
                _node(item, 'polygon', points=' '.join(f'{x-p.x},{p.y-y}' for x, y in p.poly))
            fill = 'none' if original else 'white'
            drill = _float(node, 'drill')
            if p.slot_axis:
                length = _float(node, 'slotLength')
                _node(item, 'rect', x=-length/2, y=-drill/2, width=length, height=drill, rx=drill/2,
                      fill=fill, transform=f'rotate({-parse_rot(node.get("rot"))[0]})')
            else:
                _node(item, 'circle', r=drill/2, fill=fill)


def render(package, old, exportable):
    pads = geometry(package)
    dim = dimensions(pads)
    svg = ET.Element('svg', xmlns='http://www.w3.org/2000/svg', role='img', width='1000', height='740',
                     viewBox='0 0 1000 740', fill='#172f41', attrib={'font-family': 'Arial, sans-serif'})
    _title(svg, f'{package.get("name")} footprint, top view in mm')
    _node(svg, 'rect', width=1000, height=740, fill='#f7fafb')

    def label(x, y, text, size=17, **attrs):
        _node(svg, 'text', x=x, y=y, **{'font-size': size}, **attrs).text = text

    label(40, 45, package.get('name'), 26, **{'font-weight': 'bold'})
    label(960, 42, 'TOP VIEW   /   mm     •     ' + ('CHECKED GEOMETRY' if exportable else 'DRAFT'),
          15, **{'text-anchor': 'end'})
    _node(svg, 'path', d='M40 68H960 M40 624H960', stroke='#bccbd2')
    art = _Drawing()
    group = _node(svg, 'g')
    _artwork(art, _node(group, 'g', id='outlines'), package, outlines=True)
    copper = _node(group, 'g', stroke='#824d14')
    _pads(copper, package, pads)
    _artwork(art, _node(group, 'g', id='artwork'), package, outlines=False)
    try:
        before = geometry(old) if old is not None else []
    except (ValueError, KeyError):
        # An edit can repair an invalid or incomplete original package.
        before = []
        label(760, 710, 'Original pads unavailable', 15)
    l, b, r, t = _bounds(pads + before)
    xs, ys = zip(*art.bounds, (l, -t), (r, -b), (0, 0))
    scale = min(740 / (max(xs)-min(xs)), 430 / (max(ys)-min(ys)))
    cx, cy = 530 - scale*(max(xs)+min(xs))/2, 330 - scale*(max(ys)+min(ys))/2
    group.set('transform', f'translate({cx} {cy}) scale({scale})')
    copper.set('stroke-width', str(1.4/scale))
    for hairline in group.findall(".//path[@fill='none'][@stroke-width='0']"):
        hairline.set('stroke-width', str(1.4/scale))
    if before:
        ghost = _node(group, 'g', id='original', fill='none', stroke='#9a4461',
                      **{'stroke-width': 2/scale, 'stroke-dasharray': f'{7/scale} {5/scale}'})
        _pads(ghost, old, before, True)
    if not any(p.x == p.y == 0 for p in pads):
        _node(svg, 'path', d=f'M{cx-7} {cy}h14 M{cx} {cy-7}v14', stroke='#506877')
    for p in pads:
        label(cx + scale*p.x, cy - scale*p.y, p.name, min(21, scale*p.size*.68/max(len(p.name), 1)),
              **{'text-anchor': 'middle', 'dominant-baseline': 'central', 'font-weight': 'bold'})

    l, b, r, t = _bounds(pads)
    x1, y1, x2, y2 = cx + scale*l, cy - scale*t, cx + scale*r, cy - scale*b
    _node(svg, 'path', d=f'M{x1} {y2+6}V587 M{x2} {y2+6}V587 M{x1-6} {y1}H94 M{x1-6} {y2}H94',
          stroke='#94a9b6', fill='none')
    _node(svg, 'path', d=f'M{x1} 580H{x2} M{x1-5} 585l10 -10 M{x2-5} 585l10 -10 '
          f'M101 {y1}V{y2} M96 {y1+5}l10 -10 M96 {y2+5}l10 -10', stroke='#223e55', fill='none')
    label((x1+x2)/2, 607, _number(dim['width_mm']) + ' mm', **{'text-anchor': 'middle'})
    label(0, 0, _number(dim['height_mm']) + ' mm', transform=f'translate(86 {(y1+y2)/2}) rotate(-90)',
          **{'text-anchor': 'middle'})
    if len(pads) == 2 and pads[0].y == pads[1].y and dim['gap_mm'] is not None:
        left, right = sorted(pads, key=lambda pad: pad.x)
        a, b = cx + scale*left.bbox[2], cx + scale*right.bbox[0]
        if b - a >= 72 and math.isclose((b - a) / scale, dim['gap_mm'], abs_tol=1e-6):
            _node(svg, 'path', d=f'M{a} {y1-5}V103 M{b} {y1-5}V103 M{a} 108H{b} '
                  f'M{a-5} 113l10 -10 M{b-5} 113l10 -10', stroke='#223e55', fill='none')
            label((a+b)/2, 96, _number(dim['gap_mm']) + ' gap', **{'text-anchor': 'middle'})
    types = set()
    for p in package:
        if p.tag == 'smd':
            types.add(f'{_number(_float(p, "dx"))} × {_number(_float(p, "dy"))}')
        if p.tag == 'pad':
            slot = f' × {_number(_float(p, "slotLength"))}' if p.get('slotLength') else ''
            types.add(f'Ø {_number(_float(p, "diameter"))}   drill {_number(_float(p, "drill"))}{slot}')
    label(40, 663, f'{len(pads)} pads    /    ' + ',   '.join(sorted(types)[:3]) + (' …' if len(types) > 3 else ''))
    if dim.get('pair'):
        detail = f'Pads {" – ".join(dim["pair"])}     pitch {_number(dim["pitch_mm"])}'
        if dim['gap_mm'] is not None:
            detail += f'     gap {_number(dim["gap_mm"])}'
        label(960, 663, detail, **{'text-anchor': 'end'})
    label(40, 710, 'Copper extents    /    + origin    /    nominal library geometry', 15)
    if before:
        _node(svg, 'path', d='M785 705h46', stroke='#9a4461', **{'stroke-width': 2, 'stroke-dasharray': '7 5'})
        label(844, 710, 'Original pads', 15)
    return ET.tostring(svg, encoding='unicode')
