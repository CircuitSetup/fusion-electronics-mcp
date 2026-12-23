"""Local CAM job restrictions shared by the MCP server and Fusion's main thread."""

import re

_UNSUPPORTED_TOKEN = re.compile(r"%(?!TEAMHUBNAME|PROJECTNAME|PREFIX|FROM|TO|DRILLPREFIX|ASSEMBLYPREFIX|"
                                r"DRAWINGPREFIX|IMAGEPREFIX|BOARDSIDE|FF|N)")


def validate_local_job(job):
    if not isinstance(job, dict) or job.get("output_type") not in ("directory", "zip"):
        raise ValueError("Expected a Fusion Electronics JSON CAM job with directory or zip output")
    groups = job.get("outputs")
    if not isinstance(groups, list) or not groups:
        raise ValueError("Missing CAM outputs")
    items = [job]
    for group in groups:
        if not isinstance(group, dict) or group.get("output_type") not in (
                "gerber", "drill", "assembly", "drawing", "image", "odb++"):
            raise ValueError("Unsupported CAM output type")
        rows = group.get("outputs")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("Invalid CAM output list")
        items.extend([group, *rows])
    for item in items:
        for key, value in item.items():
            if ("upload" in key.lower() or key == "use_teamhub_location") and value:
                raise ValueError("CAM export only supports local output")
            if not ("filename" in key or "path" in key or key == "output_name"):
                continue
            if (not isinstance(value, str) or value.startswith("/") or re.search(r"[:\\\x00-\x1f]", value)
                    or any(part.rstrip() == ".." for part in value.split("/")) or _UNSUPPORTED_TOKEN.search(value)):
                raise ValueError(f"Unsafe or unsupported CAM {key}: {value!r}")
