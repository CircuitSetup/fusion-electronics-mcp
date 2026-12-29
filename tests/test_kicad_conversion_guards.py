import copy
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from fusion_offline.kicad_import import footprint_to_part
from fusion_mcp import library as L, server as S


PAD='(pad "41" smd rect (at 0 0) (size 3 3) (layers "F.Cu" "F.Paste" "F.Mask"))'
THERMAL='(pad "41" thru_hole circle (at 1 1) (size 0.6 0.6) (drill 0.2) (layers "*.Cu" "*.Mask"))'
APERTURE='(pad "" smd rect (at 0 0) (size 0.9 0.9) (layers "F.Paste"))'
KEEPOUT='(zone (net 0) (net_name "") (layers "*.Cu") (keepout (tracks not_allowed) (vias not_allowed)) (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))'


class ConversionGuardsTest(unittest.TestCase):
    def convert(self, body):
        return footprint_to_part('(footprint "Module" '+body+')',part_id='module',deviceset='MODULE',prefix='U')

    def test_duplicate_physical_pad_names_are_rejected_across_pad_types(self):
        for body in (PAD+THERMAL,PAD+PAD,PAD.replace('"41"','"a"')+PAD.replace('"41"','"A"')):
            with self.subTest(body=body),self.assertRaisesRegex(ValueError,'duplicate.*pad|pad.*duplicate'):
                self.convert(body)

    def test_paste_and_mask_only_pads_are_explicitly_unsupported(self):
        for pad in (APERTURE,APERTURE.replace('F.Paste','F.Mask'),APERTURE.replace('pad ""','pad "P1"'),
                    PAD.replace(' "F.Paste"','')):
            with self.subTest(pad=pad),self.assertRaisesRegex(ValueError,'Unsupported.*(paste|mask|aperture|SMD)'):
                self.convert(PAD+pad)

    def test_keepouts_and_rule_areas_are_rejected(self):
        for area in (KEEPOUT,'(rule_area (layers "F.Cu"))'):
            with self.subTest(area=area),self.assertRaisesRegex(ValueError,'Unsupported.*(keepout|zone|rule area)'):
                self.convert(PAD+area)

    def test_footprint_and_pad_aperture_overrides_are_rejected(self):
        for field in ("solder_mask_margin", "solder_paste_margin", "solder_paste_margin_ratio"):
            override = f"({field} -0.1)"
            for body in (PAD + override, PAD[:-1] + override + ")"):
                with self.subTest(body=body), self.assertRaisesRegex(ValueError, "Unsupported.*aperture"):
                    self.convert(body)

    def test_drill_offsets_are_not_discarded(self):
        with self.assertRaisesRegex(ValueError, "Unsupported.*offset"):
            self.convert(THERMAL.replace("(drill 0.2)", "(drill 0.2 (offset 0.1 0))"))
        part, _ = self.convert(THERMAL.replace("(drill 0.2)", "(drill 0.2 (offset 0 0))"))
        self.assertEqual(part["package"]["pads"][0]["drill"], 0.2)

    def test_supported_footprint_keeps_all_distinct_physical_connections(self):
        part,_=self.convert(PAD+THERMAL.replace('"41"','"42"'))
        self.assertEqual({p['name'] for p in part['package']['smds']+part['package']['pads']},{'41','42'})
        self.assertEqual({p['pad'] for p in part['symbol']['pins']},{'41','42'})

    def test_round_surface_mount_pads_keep_their_copper_shape(self):
        for shape, width, height in (("circle", "1", "1"), ("oval", "2", "1")):
            with self.subTest(shape=shape):
                part, _ = self.convert(PAD.replace("rect", shape).replace("size 3 3", f"size {width} {height}"))
                pad, = part["package"]["smds"]
                self.assertEqual((pad["dx"], pad["dy"], pad["roundness"]),
                                 (float(width), float(height), 100))

    def test_unrepresentable_surface_mount_pad_shapes_are_rejected(self):
        for shape in ("custom", "trapezoid"):
            with self.subTest(shape=shape), self.assertRaisesRegex(ValueError, "Unsupported.*pad shape"):
                self.convert(PAD.replace("rect", shape))

    def test_unrepresentable_plated_pads_are_rejected_before_round_fallback(self):
        for pad in (THERMAL.replace("circle", "custom"),
                    THERMAL.replace("circle", "trapezoid"),
                    THERMAL.replace("circle", "rect").replace("size 0.6 0.6", "size 1.2 0.6"),
                    PAD.replace("smd", "connect")):
            with self.subTest(pad=pad), self.assertRaisesRegex(ValueError, "Unsupported.*pad"):
                self.convert(pad)

    def test_package_reuse_checks_side_roundness_and_rotation(self):
        package = {"smds": [{"name": "1", "x": 0, "y": 0, "dx": 2, "dy": 1, "roundness": 20}]}
        exported = ET.fromstring('<package><smd name="1" x="0" y="0" dx="2" dy="1" layer="1" roundness="20"/></package>')
        self.assertTrue(L.same_package(exported, package))
        for attr, value in (("layer", "16"), ("roundness", "80"), ("rot", "R90")):
            with self.subTest(attr=attr):
                different = copy.deepcopy(exported)
                different.find("smd").set(attr, value)
                self.assertFalse(L.same_package(different, package))

    def test_unnumbered_mounting_pad_stays_package_only(self):
        peg = THERMAL.replace('"41"', '""')
        part, _ = self.convert(PAD + peg)
        self.assertEqual(part['package']['mechanical_pads'], ['MT1'])
        self.assertEqual([p['pad'] for p in part['symbol']['pins']], ['41'])
        script = L.build_script(L.Part(part))
        self.assertIn("'MT1'", script)
        self.assertNotIn("CONNECT 'G$1.MT1'", script)

    def test_numbered_pad_without_copper_requires_source_correction(self):
        copperless = THERMAL.replace('"41"', '"42"').replace('(drill 0.2)', '(drill 0.6)')
        with self.assertRaisesRegex(ValueError, 'Pad 42.*no copper'):
            self.convert(PAD + copperless)

    def test_renamed_pad_uses_pin_name_from_source(self):
        part, renames = footprint_to_part('(footprint "Module" ' + PAD.replace('"41"', '"A\'"') + ')',
                                          part_id='module', deviceset='MODULE', prefix='U', pin_names={"A'": 'OUT'})
        self.assertEqual(renames, {"A'": '1'})
        self.assertEqual([(p['name'], p['pad']) for p in part['symbol']['pins']], [('OUT', '1')])

    def test_unsupported_conversion_does_not_replace_existing_part(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory); fp=base/'module.kicad_mod'; parts=base/'parts'
            fp.write_text('(footprint "Module" '+PAD+')')
            S.create_library_part(str(fp),'module','MODULE','U','MODULE',library_directory=str(parts))
            original=(parts/'module.json').read_bytes()
            for body in (PAD+THERMAL,PAD+APERTURE,PAD+KEEPOUT):
                fp.write_text('(footprint "Module" '+body+')')
                with self.assertRaises(S.ToolError):
                    S.create_library_part(str(fp),'module','MODULE','U','MODULE',overwrite=True,library_directory=str(parts))
                self.assertEqual((parts/'module.json').read_bytes(),original)

    def test_cached_duplicate_definition_is_rejected_before_any_native_call(self):
        part,_=self.convert(PAD)
        part['package']['pads']=[{'name':'41','x':1,'y':1,'drill':0.2,'diameter':0.6}]
        with tempfile.TemporaryDirectory() as directory:
            # Model a legacy cache entry created before validation on publication.
            (Path(directory) / 'module.json').write_text(json.dumps(part), encoding="utf-8")
            with patch.object(S,'session') as session:
                for operation in (lambda:S.insert_library_part('module',library_directory=directory),
                                  lambda:S.add_library_variant('module','EXISTING','NEW',library_directory=directory)):
                    with self.assertRaisesRegex(S.ToolError,'duplicate.*pad|pad.*duplicate'):
                        operation()
                self.assertEqual(session.mock_calls,[])
        for reuse in (False,True):
            with self.subTest(reuse=reuse),self.assertRaisesRegex(ValueError,'duplicate.*pad|pad.*duplicate'):
                L.build_script(L.Part(copy.deepcopy(part)),reuse_package=reuse)
            with self.subTest(reuse=reuse),self.assertRaisesRegex(ValueError,'duplicate.*pad|pad.*duplicate'):
                L.variant_script(L.Part(copy.deepcopy(part)),'EXISTING','NEW',{'G$1.GND':'41'},{'':{}},reuse_package=reuse)


if __name__=='__main__': unittest.main()
