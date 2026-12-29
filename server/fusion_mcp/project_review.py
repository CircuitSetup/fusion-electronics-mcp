"""Project reports built entirely from the selected, verified revision."""
import json
import math
import xml.etree.ElementTree as ET

from fusion_offline import bompnp, gerbers, placement_check, requirements, review
from fusion_offline.compiler.canonical import canonical_json_bytes
from fusion_offline.compiler.render import review_model, review_page
from fusion_offline.compiler.roundtrip import board_rule_snapshot, changed_board_rules
from fusion_offline.compiler.validate import revalidate_candidate, validate_candidate

from . import design_requirements
from .project_design import Design, fusion_read


def _requirements(design):
    p = design.project
    spec, sources, devices = p.requirements(design.revision)
    if not spec:
        return requirements.check(design.root, None, {})

    def evidence(ref):
        files = devices[ref]
        pins = p.data["assets"]
        def read(key):
            return json.loads(p.asset(files[key]).decode("utf-8-sig")) if key in files else {}
        return (read("pins"), pins.get(files.get("pin_source")), read("part"),
                pins.get(files.get("land_source", files.get("pin_source"))))

    return design_requirements.report(None, design.root, (spec, sources, None), project_evidence=evidence,
                                      schematic_xml=design.files["schematic"])


def _finding(check, status, detail, **target):
    return dict(check=check, status=status, detail=detail, required=False, **target)


def _locations(root):
    return {node.get("name"): (float(node.get("x")), float(node.get("y")))
            for node in root.findall("./drawing/board/elements/element")}


def _reference(locations, ref):
    if ref not in locations:
        return dict(ref=ref)
    x, y = locations[ref]
    return dict(ref=ref, x_mm=x, y_mm=y)


def _overall(summary):
    if "fail" in (summary["validation"], summary["clearance"], summary["datasheets"],
                  summary["electrical"], summary["native_drc"], summary["native_erc"]):
        return "fail"
    if (summary["validation"] != "pass" or summary["routing"] != "complete"
            or "unverified" in summary.values()):
        return "incomplete"
    return "pass"


class Review:
    def __init__(self, design, *, native_checks=False):
        self.design = design
        p = design.project
        c = design.candidate
        board, sch = design.files["board"], design.files["schematic"]
        report = (revalidate_candidate(c)[0] if c else
                  validate_candidate(sch, board, design.intent))
        native = fusion_read(design, checks=True)[2] if native_checks else {}
        placement = placement_check.check(design.root, derive_missing=True, top=None)
        electrical = review.review(design.snapshot.schematic())
        self.requirements = _requirements(design)
        datasheets = self.requirements["status"]
        if datasheets == "not_supplied":
            datasheets = "unverified"
        sites = _locations(design.root)
        self.sites = sites
        findings = report["findings"]
        for row in list(findings):
            if row["check"] in native:
                errors = native[row["check"]]
                row.update(status="fail" if errors else "pass", detail=f"{len(errors)} native findings")
                for error in errors:
                    findings.append(_finding(row["check"], "fail", error.get("description", str(error)),
                                             x_mm=error.get("x_mm"), y_mm=error.get("y_mm")))
        for row in electrical:
            findings.append(_finding(row["rule"], "fail" if row["severity"] == "error" else "unverified",
                                     row["message"], **_reference(sites, next(iter(row["refs"]), None))))
        for row in self.requirements["findings"]:
            findings.append(_finding(row["id"], row["status"], str(row["observed"]),
                                     **_reference(sites, row.get("device"))))
        violations = []
        if "pad_gaps" in placement:
            cy = placement["courtyards"]
            silk = placement["silk_on_pads"]
            for label, rows in (("pad_gap", placement["pad_gaps"]["violations"]),
                                ("courtyard", cy["overlaps"] + cy["inside"]),
                                ("silkscreen", silk["other_parts_pads"] + silk["board_silk"])):
                for row in rows:
                    ref = row.get("a", row.get("silk_of", row.get("pad", ""))).split(".")[0]
                    violations.append(_finding(label, "fail", str(row), **_reference(sites, ref)))
        clearance = ("unverified" if "pad_gaps" not in placement else "fail" if violations else "pass")
        findings.extend(violations)
        findings.append(_finding("clearance", clearance, placement.get("summary", f"{len(violations)} conflicts")))
        findings.append(_finding("datasheets", datasheets, self.requirements.get("notice", "")))
        self.model = review_model(f"{p.name} · {design.revision}", board, sch, report, request=design.request,
                                  diagnostics=design.diagnostics, policy=design.intent["routing"])
        nets = self.model["nets"]
        self.summary = self.model["status"]
        self.summary.update(
            import_eligible=c.data["status"] == report["status"] == "pass" if c else None,
            electrical="fail" if any(x["severity"] == "error" for x in electrical) else
                       "unverified" if electrical else "pass",
            clearance=clearance, clearance_count=len(violations), vias=sum(n["vias"] for n in nets),
            trace_mm=round(sum(n["length"] for n in nets), 4))
        self.status = _overall(self.summary)
        self.details = dict(summary=self.summary, validation=report, placement=placement, electrical=electrical,
                            requirements=self.requirements, native=native, nets=nets)

    def score(self, original):
        distance = sum(math.dist(xy, original.sites[ref]) for ref, xy in self.sites.items())
        return [self.summary[key] for key in ("open_connections", "clearance_count", "vias", "trace_mm")] + [
            round(distance, 4)]

    def issues(self):
        return list(dict.fromkeys(row["check"] for row in self.model["findings"]
                                  if row["status"] != "pass"))

    def write(self):
        d = self.design
        return d.project.output("reviews", d.revision, {
            "report": ("report.json", canonical_json_bytes(self.details)),
            "html": ("index.html", review_page(self.model, summary=self.summary, links=["report.json"])),
        }, self.summary)


def changes(before, after):
    rows = []
    def geometry(view):
        board = view.design.root.find("./drawing/board")
        schematic = ET.fromstring(view.design.files["schematic"])
        result = {}
        for label, node in [("Board", board), *[(f"Sheet {i}", sheet) for i, sheet in
                enumerate(schematic.findall("./drawing/schematic/sheets/sheet"), start=1)]]:
            for el in node.findall("plain/*") + node.findall("instances/instance"):
                name = el.get("part") if el.tag == "instance" else el.get("layer")
                key = (label, el.tag, name or "")
                result.setdefault(key, []).append(ET.canonicalize(ET.tostring(el)))
        return result

    old_shapes, new_shapes = geometry(before), geometry(after)
    for key in sorted(old_shapes.keys() | new_shapes.keys()):
        old, new = old_shapes.get(key, []), new_shapes.get(key, [])
        if sorted(old) != sorted(new):
            label, tag, name = key
            state = "removed" if not new else "added" if not old else "changed"
            detail = name if tag == "instance" else f"layer {name}" if name else tag
            rows.append(_finding(f"{label} {tag}", state, detail, **({"ref": name} if tag == "instance" else {})))

    for label, field, path, key in (
        ("Part", "board", "./drawing/board/elements/element", "ref"),
        ("Copper", "board", "./drawing/board/signals/signal", "net"),
        ("Schematic part", "schematic", "./drawing/schematic/parts/part", "ref"),
        ("Schematic net", "schematic", "./drawing/schematic/sheets/sheet/nets/net", "net"),
    ):
        def values(view):
            result = {}
            for el in ET.fromstring(view.design.files[field]).findall(path):
                result.setdefault(el.get("name"), []).append(ET.canonicalize(ET.tostring(el), strip_text=True))
            return result
        old, new = values(before), values(after)
        for name in sorted(old.keys() | new.keys()):
            if old.get(name) == new.get(name):
                continue
            state = "removed" if name not in new else "added" if name not in old else "changed"
            target = _reference({**before.sites, **after.sites}, name) if key == "ref" else dict(net=name)
            detail = name
            if label == "Part" and before.sites.get(name) != after.sites.get(name):
                detail += f" · {before.sites.get(name)} → {after.sites.get(name)} mm"
            rows.append(_finding(label, state, detail, **target))
    for name in changed_board_rules(board_rule_snapshot(before.design.root), board_rule_snapshot(after.design.root)):
        rows.append(_finding("Board rules", "changed", name))
    for key, value in after.summary.items():
        if value != before.summary.get(key):
            rows.append(_finding(key, "changed", f"{before.summary.get(key)} → {value}"))
    return rows


def compare(p, before, after):
    old, new = Review(Design(p, before)), Review(Design(p, after))
    rows = changes(old, new)
    summary = dict(before=before, after=after, changes=len(rows))
    for key in ("open_connections", "vias", "trace_mm", "clearance_count"):
        summary[key + "_delta"] = round(new.summary[key] - old.summary[key], 4)
    details = dict(summary=summary, changes=rows, before=old.summary, after=new.summary)
    html = review_page(new.model, before=old.model, changes=rows, summary=summary, links=["changes.json"])
    paths = p.output("reviews", after, {"html": ("index.html", html),
                                        "report": ("changes.json", canonical_json_bytes(details))}, summary)
    return summary, paths, details


def manufacturing(view, gerbers_path):
    from .server import _jlc_from_snapshot, _jlc_orientation
    design = view.design
    orientation = _jlc_orientation(design.snapshot)
    result = _jlc_from_snapshot(design.snapshot, orientation)
    missing = [ref for ref, row in orientation.items()
               if not row.get("derived") and ref not in result.orientation["from_library"]]
    cam = gerbers.check(gerbers_path, design.root, copper_layers=len(design.snapshot.board().copper_layers)
                        ) if gerbers_path else None
    summary = dict(view.summary, bom_lines=len(result.bom), bom_excluded=len(result.bom_excluded),
                   cpl_excluded=len(result.pnp_excluded),
                   orientation="unverified" if missing or result.orientation["needs_review"] else "pass",
                   gerbers="unverified" if cam is None or cam.get("status") == "unverified" else
                           "pass" if cam["ok"] else "fail")
    details = dict(summary=summary, orientation=orientation, corrections=result.orientation,
                   missing_orientation=missing, gerbers=cam, revision=design.revision, pins=design.row["files"])
    files = {key: (key + ".csv", fn(result).encode("utf-8")) for key, fn in (
        ("bom", bompnp.bom_csv), ("cpl", bompnp.pnp_csv), ("bom_excluded", bompnp.bom_excluded_csv),
        ("cpl_excluded", bompnp.pnp_excluded_csv))}
    files["report"] = ("manufacturing.json", canonical_json_bytes(details))
    paths = design.project.output("manufacturing", design.revision, files, summary)
    return summary, paths, details
