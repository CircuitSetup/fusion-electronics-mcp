"""Compare explicitly qualified two-terminal variants from the pinned project library."""
import math
import xml.etree.ElementTree as ET

from fusion_offline import land_pattern, land_pattern_profiles, solder_mask
from fusion_offline.compiler.model import _MAX_XML_BYTES
from fusion_offline.compiler.paths import read_pinned_file
from fusion_offline.sch_plan import prefix


def validate_option(ref, option):
    if not isinstance(option, dict) or any(not isinstance(option.get(k), str) or not option[k].strip()
                                           for k in ("original_mpn", "mpn", "source", "device", "value", "profile")):
        raise ValueError(f"{ref}: supply exact original and replacement identities, value, device, profile and source")
    if option.get("approved") is not True or option.get("assembly_approved") is not True:
        raise ValueError(f"{ref}: replacement and assembly approval required")
    family = prefix(ref)
    roles = {"R": ("pull_up", "pull_down", "signal"), "C": ("bypass", "signal")}
    if option.get("role") not in roles.get(family, ()):
        raise ValueError(f"{ref}: keep high-current, isolation and other critical parts unchanged")
    profile = option["profile"]
    if profile not in land_pattern_profiles.PROFILES or not profile.startswith(
            "vishay-crcw-" if family == "R" else "tdk-mlcc-"):
        raise ValueError(f"{ref}: a matching manufacturer reflow profile is required")

    def number(key):
        v = option.get(key)
        if type(v) not in (float, int) or not math.isfinite(v) or v <= 0:
            raise ValueError(f"{ref}: positive {key} required")
        return v

    if any(type(option.get(k)) is not int for k in ("stock", "quantity")) or number("stock") < number("quantity"):
        raise ValueError(f"{ref}: insufficient stock for the build")
    if number("unit_cost") > number("max_unit_cost"):
        raise ValueError(f"{ref}: replacement exceeds cost limit")
    if number("voltage_v") > number("rated_voltage_v"):
        raise ValueError(f"{ref}: insufficient voltage rating")
    if family == "R":
        if number("power_w") > number("derated_power_w"):
            raise ValueError(f"{ref}: insufficient derated power")
    elif number("required_uf") > number("effective_uf"):
        raise ValueError(f"{ref}: insufficient effective capacitance at operating bias")


def _pins(device):
    return sorted((p.get("gate"), p.get("pin"), p.get("pad")) for p in device.findall("./connects/connect"))


def _span(package):
    pads = package.findall("smd")
    if len(pads) != 2 or package.findall("pad"):
        raise ValueError("Only two-terminal SMD replacements are supported")
    dimensions = [land_pattern._pad_dimensions(p, pads[0], 0) for p in pads]

    def size(axis, extent):
        bounds = [(p[axis], p[extent]) for p in dimensions]
        if any(c is None or w is None for c, w in bounds):
            raise ValueError("Unverified pad dimensions or orientation")
        return max(c + w/2 for c, w in bounds) - min(c - w/2 for c, w in bounds)

    return sorted((size("x_mm", "width_mm"), size("y_mm", "height_mm")))


def substitute(spec, design, options, fixed):
    """Modify only a private build spec. Never reuse the old sourcing identifiers."""
    parts = {p["ref"]: p for p in spec["parts"]}
    positions = {p["ref"]: p for p in spec["board"]["placements"]}
    prerouted = {p["part"] for net in spec["nets"] if net.get("wires") or net.get("vias") for p in net["pins"]}
    libraries = {}
    for ref, option in sorted(options.items()):
        validate_option(ref, option)
        part = parts.get(ref)
        position = positions.get(ref, part and part["board"])
        if (not part or not position or ref in fixed or ref in prerouted or position.get("off_grid")
                or position.get("allow_outside")
                or position["fixed"] or position.get("optimize_placement") is False):
            raise ValueError(f"{ref}: protected, unavailable or pre-routed part")
        element = design.root.find(f".//elements/element[@name='{ref}']")
        attrs = {a.get("name"): a.get("value") for a in element.findall("attribute")}
        if (option["original_mpn"] != attrs.get("MPN") or option["value"] != part["value"]
                or option["mpn"] == option["original_mpn"]):
            raise ValueError(f"{ref}: replacement does not match the original MPN and value")
        if part["library"] not in libraries:
            asset = next(a for a in spec["libraries"] if a["name"] == part["library"])
            libraries[part["library"]] = ET.fromstring(read_pinned_file(asset["path"], asset["sha256"], _MAX_XML_BYTES))
        library = libraries[part["library"]]
        ds = next(d for d in library.findall(".//deviceset") if d.get("name") == part["deviceset"])
        devices = {d.get("name", ""): d for d in ds.findall("devices/device")}
        old, new = devices[part["device"]], devices.get(option["device"])
        if new is None or len(_pins(old)) != 2 or _pins(old) != _pins(new):
            raise ValueError(f"{ref}: require a library variant with identical pin mapping")
        packages = {p.get("name"): p for p in library.findall(".//packages/package")}
        if new.get("package") not in packages:
            raise ValueError(f"{ref}: missing replacement package")
        original = _span(packages[old.get("package")])
        smaller = _span(packages[new.get("package")])
        if any(a > b for a, b in zip(smaller, original)) or math.prod(smaller) >= math.prod(original):
            raise ValueError(f"{ref}: replacement pad envelope must be smaller")
        technology = option.get("technology", "")
        tech = next((t for t in new.findall("technologies/technology") if t.get("name", "") == technology), None)
        if tech is None:
            raise ValueError(f"{ref}: missing replacement technology")
        new_attrs = {a.get("name"): a.get("value") for a in tech.findall("attribute")}
        code = (new_attrs.get("JLCPCB") or "").strip()
        if new_attrs.get("MPN") != option["mpn"] or not code or code == attrs.get("JLCPCB"):
            raise ValueError(f"{ref}: exact MPN and distinct JLCPCB code required on the library variant")
        if set(part["attributes"]) - {"MPN", "JLCPCB"} - new_attrs.keys():
            raise ValueError(f"{ref}: replacement would inherit unverified part attributes")
        part.update(device=option["device"], technology=technology, attributes=new_attrs)


def verify_variant(before, after, options):
    """Check the actual emitted pair including pin assignments and all unchanged devices."""
    def unchanged(schematic):
        doc = ET.fromstring(schematic).find("./drawing/schematic")
        # The pinned compiler embeds only packages/devices used by this revision.
        doc.remove(doc.find("libraries"))
        for part in doc.findall("parts/part"):
            if part.get("name") in options:
                for key in ("device", "technology"):
                    part.attrib.pop(key, None)
                for attr in part.findall("attribute"):
                    part.remove(attr)
        return ET.tostring(doc)

    if unchanged(before.files["schematic"]) != unchanged(after.files["schematic"]):
        raise ValueError("Unexpected schematic change during package comparison")
    if not solder_mask.check(after.root, refs=options)["ok"]:
        raise ValueError("Insufficient solder mask spacing for the replacement")
    changes = []
    for ref, option in sorted(options.items()):
        old, new = [d.root.find(f".//elements/element[@name='{ref}']") for d in (before, after)]
        identity = dict(package=new.get("package"), mpn=option["mpn"],
                        land_pattern_profile=dict(id=option["profile"], package_source=option["source"]))
        checks = land_pattern.compare(after.root, ref, identity, None)
        if any(row["status"] != "pass" and not (row["status"] == "unknown" and
               row["rule_id"] in ("land_pattern.mask", "land_pattern.paste"))
               for row in checks):
            raise ValueError(f"{ref}: manufacturer land pattern does not match the candidate")
        changes.append(dict(ref=ref, original_package=old.get("package"), package=new.get("package"),
                            original_mpn=option["original_mpn"], mpn=option["mpn"], source=option["source"],
                            unverified=["native mask openings", "paste apertures"]))
    return changes


def improves(reference, proposed):
    """Require a real routing benefit relative to the best unchanged-package attempt."""
    if any(proposed[k] > reference[k] for k in ("clearance_count", "open_connections")):
        return False
    return (proposed["open_connections"] < reference["open_connections"]
            or proposed["vias"] < reference["vias"]
            or (proposed["vias"] == reference["vias"] and
                reference["trace_mm"] - proposed["trace_mm"] >= max(.25, reference["trace_mm"] * .05)))
