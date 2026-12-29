import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from tools import gen_jlc_stackups as gen


CATALOG = Path(gen.DATA)


class JlcStackupGenerationTest(unittest.TestCase):
    def test_parse_a_thin_prepreg_as_dielectric(self):
        html = "<p>1) JLC04161H-1080 Stackup</p>" + "".join(
            f"<p>{value}</p>" for value in
            ("0.035mm", "1080*1", "0.065mm", "0.0152mm", "0.9mm", "0.0152mm", "1080*1", "0.12mm", "0.035mm")
        )
        layers = gen.parse(html)["JLC04161H-1080"]
        self.assertEqual(layers[1], {"kind": "prepreg", "glass": "1080", "mm": 0.065})
        self.assertEqual(sum(row["kind"] == "copper" for row in layers), 4)

    def test_bad_later_stackup_leaves_earlier_presets_intact(self):
        data = json.loads((CATALOG / "jlc_stackups.json").read_bytes())
        good = data["stackups"]["JLC04161H-1080"]
        data["stackups"] = {"JLC04161H-1080": good, "JLC04161H-THIN": [good[0], *good]}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "stackups").mkdir()
            (root / "rules").mkdir()
            source = root / "catalog.json"
            source.write_text(json.dumps(data), encoding="utf-8")
            preset = root / "stackups" / "JLC04161H-1080 4-layer.estackup"
            preset.write_bytes(b"prior preset")
            with (patch.object(gen, "SRC", str(source)), patch.object(gen, "DATA", str(root)),
                  self.assertRaises(ValueError)):
                gen.build()
            self.assertEqual(preset.read_bytes(), b"prior preset")
            self.assertEqual(list((root / "rules").iterdir()), [])

    def test_source_fetch_rejects_unrecognized_tables_before_replacing_catalog(self):
        from io import BytesIO

        with TemporaryDirectory() as directory:
            source = Path(directory) / "catalog.json"
            source.write_bytes(b"prior catalog")
            with (patch.object(gen, "SRC", str(source)),
                  patch.object(gen.urllib.request, "urlopen", return_value=BytesIO(b"<p>No catalog tables</p>")),
                  self.assertRaises(ValueError)):
                gen.fetch()
            self.assertEqual(source.read_bytes(), b"prior catalog")

    def test_bundled_presets_align_classic_setup_and_copper_thickness_with_v2(self):
        for file in sorted((CATALOG / "rules").glob("*.edru")):
            with self.subTest(file=file.name):
                root = ET.parse(file).getroot()
                params = {node.get("name"): node.get("value") for node in root.findall(".//designrules/param")}
                native = root.findall(".//layerstackup/layerdef[@type='Signal']")
                ids = [int(layer.get("layer")) for layer in native]
                classic = [int(n) for n in re.findall(r"\d+", params["layerSetup"])]
                self.assertEqual(classic, [n if n < 9 else n - 240 for n in ids])
                indexed = params["mtCopper"].split()
                self.assertEqual([indexed[n - 1 if n < 9 else n - 49] for n in classic],
                                 [layer.find("material").get("thickness") for layer in native])
                insulators = [layer for layer in root.findall(".//layerstackup/layerdef")
                              if layer.get("type") in ("Core", "Prepreg")]
                gaps = params["mtIsolate"].split()
                self.assertEqual(len(gaps), 15)
                self.assertEqual([gaps[n - 1 if n < 9 else n - 49] for n in classic[:-1]],
                                 [layer.find("material").get("thickness") for layer in insulators])
                self.assertEqual(re.findall(r"[+*]", params["layerSetup"]),
                                 ["*" if layer.get("type") == "Core" else "+" for layer in insulators])
