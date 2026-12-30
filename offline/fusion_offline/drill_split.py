"""Partition an already verified, combined through-drill job without moving any cut."""
from io import BytesIO
from pathlib import PurePosixPath
import re
from zipfile import ZipFile, ZIP_DEFLATED

from . import design, gerbers as G


def _partition(data, name, nominal):
    lines = data.decode("ascii").splitlines()
    commands = [line.partition(";")[0].strip().upper() for line in lines]
    if (not commands or commands[0] != "M48" or commands.count("M48") != 1
            or commands[-1] != "M30" or commands.count("M30") != 1
            or commands.count("%") != 1 or sum(s.startswith("METRIC") for s in commands) != 1):
        raise ValueError("Expected one complete metric Excellon program")
    header = commands.index("%")
    tools = [int(m[1]) for s in commands[:header] if (m := re.match(r"T(\d+)C", s))]
    if not tools or len(set(tools)) != len(tools):
        raise ValueError("Ambiguous combined drill tool table")
    for i, line in enumerate(commands):
        if not line:
            continue
        pattern = (r"M48|FMAT,2|ICI,OFF|METRIC(?:,[LT]Z(?:,0+\.0+)?)?|T\d+C[\d.]+|%" if i <= header else
                   r"T\d+|M30|M71|M1[56]|G0?5|G90|ICI,OFF|(?:G0?[01])?[XY][XY+\-.\d]*(?:G85[XY+\-.\d]+)?")
        if not re.fullmatch(pattern, line):
            raise ValueError(f"Unsupported combined drill command {line!r}")
    hits = []
    actual = G.read_excellon(lines, name, hit_lines=hits)
    if (any(kind or span not in (None, G.THROUGH) for kind, span in actual.specs)
            or any(s.plated is not None for s in actual.slots)
            or any(span != G.THROUGH for _, span in nominal.specs)):
        raise ValueError("Expected unclassified through drills only")

    # Match at output resolution. Never infer plating from a tool number or a nearest hit.
    nonplated, used = set(), set()
    for line, (diameter, x, y) in zip(hits, actual.holes, strict=True):
        matches = [i for i, (d, a, b) in enumerate(nominal.holes)
                   if max(abs(x-a), abs(y-b)) <= .001]
        if (len(matches) != 1 or matches[0] in used
                or abs(nominal.holes[matches[0]][0] - diameter) > .001):
            raise ValueError(f"Ambiguous or unmatched drill at {(x, y)}")
        used.add(matches[0])
        if nominal.specs[matches[0]][0] == "NPTH":
            nonplated.add(line)
    if len(used) != len(nominal.holes) or not nonplated or (len(nonplated) == len(hits) and not actual.slots):
        raise ValueError("Expected complete PTH and NPTH populations")
    for cut in actual.slots:
        if sum(cut.same_path(s, .001) and abs(cut.width-s.width) <= .001 for s in nominal.slots) != 1:
            raise ValueError("Ambiguous or unmatched plated slot")

    for kind in ("PTH", "NPTH"):
        # Retain the input tools, unit declaration and literal coordinates. All slot commands
        # and Fusion's following centre records stay together in the plated program.
        program = [lines[0], f";TYPE={kind}", *lines[1:header+1]]
        for i in range(header+1, len(lines)):
            if kind == "PTH":
                keep = i not in nonplated
            else:
                keep = i in nonplated or re.fullmatch(r"T\d+|M30|M71|G90|ICI,OFF", commands[i])
            if keep:
                program.append(lines[i])
        filename = str(PurePosixPath(name).with_name(f"drill_{kind}.drl"))
        check = G.read_excellon(program, filename)
        expected = [p for i, p in zip(hits, actual.holes) if (i in nonplated) == (kind == "NPTH")]
        slots = actual.slots if kind == "PTH" else []
        if (check.holes != expected or len(check.slots) != len(slots)
                or any(s.width != t.width or not s.same_path(t, 0) for s, t in zip(slots, check.slots))):
            raise ValueError("Drill separation changed coordinates or tool sizes")
        yield filename, ("\n".join(program) + "\n").encode("ascii")


def separate(data, root):
    board = design.parse_board_design(root)
    nominal, _ = G.design_holes(root, design=board)
    def verify(payload):
        result = G.check(BytesIO(payload), root, len(board.copper_layers), tol_mm=.001)
        if not result["ok"]:
            raise ValueError("CAM verification failed: " + "; ".join(result["problems"][:5]))
        return result

    output = BytesIO()
    with ZipFile(BytesIO(data)) as archive:
        files = G.cam_files(archive)
        drills = [f for f in files if G.classify(PurePosixPath(f.filename).name) == ("drill", "")]
        if len(drills) != 1:
            raise ValueError("Expected exactly one combined drill file")
        verify(data)
        drill = drills[0]
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as out:
            for entry in files:
                if entry != drill:
                    out.writestr(entry.filename, archive.read(entry))
            for name, content in _partition(archive.read(drill), drill.filename, nominal):
                out.writestr(name, content)
    payload = output.getvalue()
    return payload, verify(payload)
