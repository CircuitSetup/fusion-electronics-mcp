import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path
from unittest.mock import patch
from fusion_mcp import server as S
from fusion_mcp.library import Library
from test_datasheet_parts import FP
class PerCallLibraryTest(unittest.TestCase):
    def test_invalid_or_unserializable_part_does_not_replace_existing_definition(self):
        from test_library_variants import plug_part

        with tempfile.TemporaryDirectory() as temp:
            library = Library(temp)
            part = plug_part().data
            path = Path(library.add(part))
            original = path.read_bytes()
            invalid = {**part, "symbol": {**part["symbol"], "pins": []}}
            with self.assertRaisesRegex(ValueError, "Unmapped"):
                library.add(invalid, overwrite=True)
            with self.assertRaises(TypeError):
                library.add({**part, "not_json": object()}, overwrite=True)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(library.get(part["id"]).data, part)
            self.assertEqual(list(Path(temp).iterdir()), [path])

    def test_concurrent_create_publishes_once_without_overwrite(self):
        from test_library_variants import plug_part

        with tempfile.TemporaryDirectory() as temp:
            left, right = Library(temp), Library(temp)
            # Force both legacy pre-checks to observe the same path before publishing.
            barrier = Barrier(2, timeout=5)
            real_exists = __import__("os").path.exists

            def exists(path):
                exists = real_exists(path)
                if str(path).endswith("plug-test.json"):
                    barrier.wait()
                return exists

            def add(library, label):
                try:
                    return Path(library.add({**plug_part().data, "description": label}))
                except FileExistsError:
                    return None

            with patch("fusion_mcp.library.os.path.exists", side_effect=exists), ThreadPoolExecutor(2) as pool:
                results = list(pool.map(add, (left, right), ("left", "right")))
            winner, = [path for path in results if path is not None]
            self.assertEqual(json.loads(winner.read_bytes())["description"], ("left", "right")[results.index(winner)])

    def test_two_design_libraries_do_not_change_default_or_each_other(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); fp=root/'test.kicad_mod';fp.write_text(FP)
            a=root/'a'; b=root/'b'; default=Library(str(root/'default'))
            with patch.object(S,'library',default):
                for path,ds in [(a,'A'),(b,'B')]:
                    S.create_library_part(str(fp),'same-id',ds,'U',ds,library_directory=str(path))
                self.assertEqual(S.get_library_part('same-id',library_directory=str(a))['deviceset'],'A')
                self.assertEqual(S.get_library_part('same-id',library_directory=str(b))['deviceset'],'B')
                self.assertEqual(S.search_library('',library_directory=str(a))[0]['id'],'same-id')
                self.assertEqual(default.parts,{})
                self.assertFalse((root/'default').exists())
if __name__=='__main__': unittest.main()
