from types import SimpleNamespace
import unittest

from fusion_mcp.sch_blocks import BlockSchematic


class PadMappingTest(unittest.TestCase):
    def test_colliding_explicit_and_implicit_pad_mappings_are_rejected(self):
        for mapping in ({'1': 'A', '2': 'A'}, {'1': '2'}):
            with self.subTest(mapping=mapping):
                block = BlockSchematic(
                    {'parts': {'U1': {'pads': ['1', '2'], 'footprint': 'PK', 'value': ''}},
                     'nets': {'VCC': [('U1', '1')], 'GND': [('U1', '2')]}},
                    {'U1': 'D@L'}, {'U1': mapping})
                geo = {'U1': SimpleNamespace(pad_pin={'A': 'P1', '2': 'P2'})}
                _, errors = block.pad_nets(geo)
                self.assertTrue(errors)
                self.assertIn('U1', errors[0])
