"""Local evidence I/O and append-only review records."""
from pathlib import Path
import datetime
import hashlib
import json
from fusion_offline import pin_evidence as E
from fusion_offline import design as D
from fusion_offline import land_pattern

from . import datasheets, design_store

def _source_hash(path, source):
    if not isinstance(source, str) or not source:
        return None
    source = Path(path).resolve().parent / source
    try:
        return hashlib.sha256(source.read_bytes()).hexdigest()
    except OSError:
        return None


def load(path):
    e = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    return e, _source_hash(path, e['source'])


def check_land_pattern(root, ref, path, evidence, actual_sha256, *, identity=None):
    pattern = evidence.get('land_pattern')
    if isinstance(pattern, dict) and 'source' in pattern:
        actual_sha256 = _source_hash(path, pattern['source'])
    return land_pattern.compare(root, ref, evidence, actual_sha256, identity=identity)


def record_review(path,expected_content_sha256,status,reviewer):
    if status not in ('approved','rejected') or not reviewer.strip(): raise ValueError('Explicit approval/rejection and named reviewer required')
    path = Path(path).resolve()
    with design_store.locked():
        e, actual = load(path)
        if E.content_hash(e) != expected_content_sha256:
            raise ValueError('Evidence changed since review')
        if not actual or actual != e.get('sha256'):
            raise ValueError('Datasheet unavailable or changed')
        pattern = e.get('land_pattern')
        if status == 'approved' and isinstance(pattern, dict) and 'source' in pattern:
            drawing_hash = _source_hash(path, pattern['source'])
            if not drawing_hash or drawing_hash != pattern.get('sha256'):
                raise ValueError('Land-pattern drawing unavailable or changed')
        e.setdefault('reviews', []).append({'status': status, 'reviewer': reviewer,
                                           'reviewed_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                           'content_sha256': expected_content_sha256})
        # Preserve the exact pre-review bytes beside the record before replacing it.
        raw = path.read_bytes()
        backup = path.with_name(path.name + '.' + hashlib.sha256(raw).hexdigest() + '.bak')
        if not backup.exists():
            datasheets._save_bytes(backup, raw)
        datasheets._save(path, e)
    return {'status':status,'content_sha256':expected_content_sha256,'backup':str(backup)}


def check(session,library,part_ids=None):
    from .edit_plan import snapshot
    with session.bridge.lock.hold('read-only datasheet comparison'):
        before=snapshot(session,[]); sch=D.parse_schematic_design(D.read_xml(before['sch_xml'].encode()))
        board = D.read_xml(before['board_xml'].encode()) if before['board_xml'] else None
        out=[]; evidence={}; selected={}
        footprints = []
        references = {}
        for pid in part_ids if part_ids is not None else library.parts:
            p=library.get(pid).data; selected[pid]=p
            path=Path(library.directory).parent/'pin-evidence'/f'{pid}.json'
            if path.is_file():
                e,actual=load(path); evidence[pid]=e; out+=E.validate_pin_evidence(p,e,actual)
            else:
                e, actual = {}, None
                out.append(E.finding('missing_evidence','unknown',refs=[pid]))
            attrs = p.get('attributes', {})
            identity = {'mpn': attrs.get('MPN') or attrs.get('MP'), 'package': p.get('package', {}).get('name'),
                        'land_pattern_profile': p.get('land_pattern_profile')}
            references[pid] = []
            for placed in E.placed_parts(sch, p):
                mpn = placed.attributes.get('MPN') or placed.attributes.get('MP')
                if mpn and identity['mpn'] and mpn != identity['mpn']:
                    continue
                references[pid].append(placed.name)
                footprints += check_land_pattern(board, placed.name, path, e, actual, identity=identity)
        out += E.compare_pin_evidence(sch, selected, evidence, references)
        after=snapshot(session,[])
        if before!=after: raise ValueError('Design changed during read-only evidence check')
        return {**E.report(out), 'land_pattern': E.report(footprints)}
