"""Stateless MCP tools for local EAGLE library proposals."""
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from fusion_offline import footprint_editor as editor, footprint_generator, footprint_svg
from fusion_offline.compiler.canonical import canonical_json_bytes, eagle_xml_bytes
from fusion_offline.compiler.model import _MAX_SPEC_BYTES, _MAX_XML_BYTES, _object, _unique_json_object
from fusion_offline.compiler.paths import _read_local_file, atomic_directory, read_pinned_file
from fusion_offline.pin_evidence import content_hash

from .candidate_compiler import _input_errors, _output_directory

_EVIDENCE = Draft202012Validator(json.loads((Path(__file__).parent / 'data/pin-evidence.schema.json').read_bytes()))


@_input_errors
def inspect_footprint(source_lbr_path: str, package: str = '') -> dict[str, Any]:
    """List package names in an absolute local EAGLE XML .lbr or inspect an exact package.
    Returns the source SHA-256, pad geometry in mm, original object indices and dependent devices."""
    raw = _read_local_file(source_lbr_path, _MAX_XML_BYTES)
    return {'source_sha256': sha256(raw).hexdigest(), **editor.inspect(editor.read_library(raw), package)}


def _evidence(path):
    if path is None:
        return {}, None, None
    if not isinstance(path, str):
        raise ValueError('Expected an absolute pin-evidence path')
    raw = _read_local_file(path, _MAX_SPEC_BYTES)
    data = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique_json_object)
    if error := next(_EVIDENCE.iter_errors(data), None):
        raise ValueError(f'Invalid pin evidence at {error.json_path}: {error.message}')
    if 'land_pattern' in data and 'land_pattern_profile' in data:
        raise ValueError('Choose a manufacturer drawing or a catalogued profile')
    if (any(not data[k].strip() for k in ('mpn', 'package', 'part_id', 'revision', 'source'))
            or any(not row['datasheet_name'].strip() for row in data['pins'])
            or any(not r[k].strip() for r in data['reviews'] for k in ('reviewer', 'reviewed_at'))):
        raise ValueError('Pin evidence requires nonblank identities, revision, source and review details')

    def digest(record):
        source = record.get('source')
        if not isinstance(source, str) or not source:
            return None
        try:
            raw = _read_local_file(Path(path).parent / source, 64 * 1024 * 1024)
        except OSError:
            return None
        return sha256(raw).hexdigest()

    drawing = data.get('land_pattern', {})
    if 'source' in drawing and not all(drawing[k].strip() for k in ('source', 'revision')):
        raise ValueError('Reference the manufacturer drawing and revision')
    source_hash = digest(data)
    return data, source_hash, digest(drawing) if 'source' in drawing else source_hash


def _build(plan, *, initial=False):
    generating = isinstance(plan, dict) and 'family' in plan
    fields = 'family dimensions deviceset prefix' if generating else 'source_lbr_path source_sha256 package variant new_part'
    _object(plan, 'footprint plan', fields + ' changes evidence_path', 'evidence_sha256')
    evidence, source_hash, drawing_hash = _evidence(plan['evidence_path'])
    if evidence:
        pin = content_hash(evidence)
        if not initial and plan.get('evidence_sha256') != pin:
            raise ValueError('Pin or drawing evidence changed. Prepare a new proposal.')
        plan = dict(plan, evidence_sha256=pin)
    if generating:
        if not evidence or not isinstance(plan['family'], str):
            raise ValueError('A generated package requires a family and pin evidence')
        root, target = footprint_generator.create(plan['family'], plan['dimensions'], evidence,
                                                  plan['deviceset'], plan['prefix'], plan['changes'])
        old, raw = None, footprint_generator.PROLOG
    else:
        if not isinstance(plan['source_lbr_path'], str) or not isinstance(plan['package'], str):
            raise ValueError('Expected a library path and a package name')
        raw = read_pinned_file(plan['source_lbr_path'], plan['source_sha256'], _MAX_XML_BYTES)
        root = editor.read_library(raw)
        target, old = editor.edit(root, plan['package'], plan['changes'], plan['variant'], plan['new_part'], evidence)
    candidate = eagle_xml_bytes(root, raw)
    report, pads = editor.validate(root, target, evidence, source_hash, drawing_hash)
    if evidence:
        report['datasheet'] = {k: evidence[k] for k in ('mpn', 'part_id', 'source', 'revision', 'pages', 'sha256')}
        report['datasheet']['pin_count'] = len(evidence['pins'])
        if 'land_pattern_profile' in evidence:
            report['datasheet']['profile'] = evidence['land_pattern_profile']
        elif 'land_pattern' in evidence:
            report['datasheet']['drawing'] = {k: v for k, v in evidence['land_pattern'].items() if k != 'pads'}
    return {**report, 'plan': plan, 'candidate_sha256': sha256(candidate).hexdigest(),
            'dimensions': footprint_svg.dimensions(pads),
            **editor.inspect(root, target.get('name'))}, candidate, target, old


@_input_errors
def edit_footprint(source_lbr_path: str, source_sha256: str, package: str, changes: list[dict],
                   evidence_path: str | None = None, variant: dict | None = None,
                   new_part: dict | None = None) -> dict[str, Any]:
    """Plan geometry edits to a pinned .lbr without writing it. Use inspect_footprint first.
    Set fields in mm by pad name ({"pad":"1","dx":0.45,"x":-0.425}) or original object
    index. Use rot in degrees. A plated slot uses {"pad":"1","shape":"slot","drill":0.6,
    "slotLength":1.7,"diameter":1,"rot":90} (overall length, land width, long-axis angle).
    Add geometry with {"add":"hole","x":0,"y":0,"drill":1}
    or remove non-pad geometry with {"index":2,"remove":true}. Optional variant requires
    deviceset, device, new_device and new_package. For missing symbols or pins use new_part
    {deviceset,prefix} instead, with a new package name in the evidence. This preserves the old
    package and generates the full mapping. Supply an absolute pin-evidence JSON path
    for validation. All terminals including unused/NC/DNC/exposed pads require distinct pins.
    Pass the returned plan to preview_footprint, validate_footprint and export_footprint."""
    return _build(dict(source_lbr_path=source_lbr_path, source_sha256=source_sha256, package=package,
                       changes=changes, variant=variant, new_part=new_part, evidence_path=evidence_path), initial=True)[0]


@_input_errors
def create_footprint(family: str, dimensions: dict, evidence_path: str, deviceset: str, prefix: str,
                     changes: list[dict] | None = None) -> dict[str, Any]:
    """Plan a new local .lbr from exact manufacturer dimensions (mm) and a full pin-evidence
    JSON path. Every terminal needs its own gate, unique pin, direction and pad, even if
    unwired. Use e.g. GND@2 and GND@5 for repeated names. No automatic engineering approval.
    passive: dx,dy,gap. soic/sot: pins,pitch,span_x,length,width. qfn/qfp: pins_x,pins_y
    per side,pitch,span_x,span_y,length,width. Spans are pad centre distances. Length runs
    outward. Top view, start upper left, descend left edge. Connector (family connector):
    rows,columns,pitch,row_pitch,drill,diameter or dx,dy. Names default to row-major 1..N.
    Optional names, roundness, body and courtyard [w,h], pin1 [x,y,r], IC exposed
    {name,dx,dy,paste:{columns,rows,dx,dy,gap}}. Extra geometry uses edit_footprint changes.
    Preview the returned plan before export_footprint."""
    return _build(dict(family=family, dimensions=dimensions, evidence_path=evidence_path, deviceset=deviceset,
                       prefix=prefix, changes=[] if changes is None else changes), initial=True)[0]


@_input_errors
def validate_footprint(plan: dict) -> dict[str, Any]:
    """Recheck a returned plan against the pinned source, all devices, reviewed datasheet and
    pad-by-pad manufacturer drawing. Inspect findings and manual_checks even if exportable."""
    return _build(plan)[0]


def _publish(result, svg, directory, library=None):
    target = _output_directory(directory)
    with atomic_directory(target) as stage:
        (stage / 'preview.svg').write_text(svg, encoding='utf-8')
        (stage / 'validation.json').write_bytes(canonical_json_bytes(result))
        if library is not None:
            (stage / 'footprint.lbr').write_bytes(library)
    paths = {'preview_path': str(target / 'preview.svg'), 'report_path': str(target / 'validation.json')}
    if library is not None:
        paths['library_path'] = str(target / 'footprint.lbr')
    return {**result, **paths}


@_input_errors
def preview_footprint(plan: dict, output_directory: str | None = None) -> dict[str, Any]:
    """Return a dimensioned SVG of the proposal, including original pad outlines for edits.
    With a new compiler workspace directory, publish just preview.svg and validation.json."""
    result, _, package, old = _build(plan)
    svg = footprint_svg.render(package, old, result['exportable'])
    if output_directory is None:
        return {**result, 'svg': svg}
    return _publish(result, svg, output_directory)


@_input_errors
def export_footprint(plan: dict, expected_candidate_sha256: str, output_directory: str) -> dict[str, Any]:
    """Rebuild a reviewed plan and publish footprint.lbr, preview.svg and validation.json in
    a new compiler workspace directory. Requires the candidate SHA-256 and approved matching
    pin and land-pattern evidence. Never writes to Fusion. Check native mask, paste and models."""
    result, library, package, old = _build(plan)
    if result['candidate_sha256'] != expected_candidate_sha256:
        raise ValueError('Candidate SHA-256 changed. Review the new preview.')
    if not result['exportable']:
        raise ValueError('Footprint export blocked. Inspect validate_footprint findings.')
    return _publish(result, footprint_svg.render(package, old, True), output_directory, library)
