import json
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator


class PinEvidenceSchemaTest(unittest.TestCase):
    def test_part_specific_land_pattern_is_valid_pin_evidence(self):
        schema = Path(__file__).resolve().parents[1] / "library" / "pin-evidence.schema.json"
        record = {
            "version": 1, "part_id": "switch", "mpn": "TEST-SW", "package": "SMD-2",
            "source": "pinout.pdf", "revision": "A", "sha256": "a" * 64, "pages": [1], "reviews": [],
            "pins": [
                {"pad": pad, "gate": "G$1", "pin": pad, "direction": "pas", "datasheet_name": pad,
                 "intent": "signal", "net": None, "domain": None, "alternate_function": None,
                 "pages": [1], "uncertain": False}
                for pad in ("1", "2")
            ],
            "land_pattern": {
                "source": "drawing.pdf", "revision": "B", "sha256": "b" * 64, "pages": [2],
                "anchor_pad": "1", "axis_pad": "2",
                "pads": {
                    "1": {"kind": "smd", "x_mm": 0, "y_mm": 0, "width_mm": [0.55, 0.65], "height_mm": 0.75},
                    "2": {"kind": "smd", "x_mm": 1, "y_mm": 0, "width_mm": [0.55, 0.65], "height_mm": 0.75},
                },
            },
        }
        validator = Draft202012Validator(json.loads(schema.read_bytes()))
        bundled = schema.parents[1] / 'server/fusion_mcp/data/pin-evidence.schema.json'
        self.assertEqual(json.loads(bundled.read_bytes()), validator.schema)
        self.assertEqual(list(validator.iter_errors(record)), [])
        record["land_pattern"]["pads"]["1"]["width_mm"] = [0.55]
        self.assertFalse(validator.is_valid(record))
