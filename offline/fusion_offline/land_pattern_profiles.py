"""Reusable manufacturer land patterns keyed by the verified package variant and process."""


def _chip(source, gap, width, height):
    gap_range = gap if isinstance(gap, list) else [gap, gap]
    width_range = width if isinstance(width, list) else [width, width]
    dimensions = {'kind': 'smd', 'layer': 1, 'y_mm': 0, 'width_mm': width, 'height_mm': height}
    return {**source, 'anchor_pad': '1', 'axis_pad': '2', 'gap_mm': gap, 'nonpolar': True,
            'pads': {'1': dict(dimensions, x_mm=0),
                     '2': dict(dimensions, x_mm=[g + w for g, w in zip(gap_range, width_range)])}}


_VISHAY = {'source': 'https://www.vishay.com/docs/20008/dcrcw.pdf#page=9',
           'revision': 'Vishay 20008, 09-Jul-2024', 'pages': [9]}
_TDK = {'source': 'https://product.tdk.com/en/system/files/dam/doc/product/capacitor/ceramic/mlcc/specification/mlccspec_commercial_general_midvoltage_en.pdf#page=19',
        'revision': 'TDK GC11010030', 'pages': [19]}

PROFILES = {
    'vishay-crcw-0402-reflow': _chip(_VISHAY, 0.45, 0.60, 0.60),
    'vishay-crcw-0603-reflow': _chip(_VISHAY, 0.75, 0.75, 1.00),
    'vishay-crcw-0805-reflow': _chip(_VISHAY, 1.00, 0.95, 1.45),
    'vishay-crcw-1206-reflow': _chip(_VISHAY, 1.50, 1.05, 1.80),
    'tdk-mlcc-0402-reflow': _chip(_TDK, [0.3, 0.5], [0.35, 0.45], [0.4, 0.6]),
    'tdk-mlcc-0603-reflow': _chip(_TDK, [0.6, 0.8], [0.6, 0.8], [0.6, 0.8]),
    'tdk-mlcc-0805-reflow': _chip(_TDK, [0.9, 1.2], [0.7, 0.9], [0.9, 1.2]),
    'tdk-mlcc-1206-reflow': _chip(_TDK, [2.0, 2.4], [1.0, 1.2], [1.1, 1.6]),
    'ti-dbv0005a': {
        'source': 'https://www.ti.com/lit/ml/mpds018t/mpds018t.pdf#page=2',
        'revision': 'TI drawing 4214839/K', 'pages': [2], 'anchor_pad': '1', 'axis_pad': '5',
        'pads': {name: {'kind': 'smd', 'layer': 1, 'x_mm': x, 'y_mm': y,
                        'width_mm': 1.1, 'height_mm': 0.6, 'corner_radius_mm': 0.05}
                 for name, (x, y) in {'1': (0, 0), '2': (0, -0.95), '3': (0, -1.90),
                                      '4': (2.6, -1.90), '5': (2.6, 0)}.items()},
    },
    'ti-d0008a': {
        'source': 'https://www.ti.com/lit/ds/symlink/tl052.pdf#page=31',
        'revision': 'TI drawing 4214825/C', 'pages': [31], 'anchor_pad': '1', 'axis_pad': '8',
        'pads': {str(name): {'kind': 'smd', 'layer': 1, 'x_mm': 0 if name <= 4 else 5.4,
                            'y_mm': -1.27 * (min(name, 9 - name) - 1), 'width_mm': 1.55, 'height_mm': 0.6,
                            'corner_radius_mm': 0.05} for name in range(1, 9)},
    },
}


def resolve(binding):
    if isinstance(binding, dict):
        name, source = binding.get('id'), binding.get('package_source')
        if isinstance(name, str) and isinstance(source, str) and source.strip():
            return PROFILES.get(name)
    return None
