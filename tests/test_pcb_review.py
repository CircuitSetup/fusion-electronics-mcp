"""Offline review acceptance, including the file:// experience when Playwright is installed."""
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fusion_mcp import candidate_compiler as adapter
from fusion_offline.compiler.compile import compile_candidate
from fusion_offline.compiler.routing_job import plan_routing_job, promote_routing_job
from test_compiler_schema import minimal_design


class PCBReviewTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        spec = minimal_design()
        spec["schematic"]["sheets"].append({"number": 2, "description": "Extra </script><script>bad()</script>"})
        source = self.root / "design.json"
        source.write_bytes(json.dumps(spec).encode())
        self.base = compile_candidate(source, sha256(source.read_bytes()).hexdigest(), self.root / "base")

    def test_scope_is_independent_of_validation(self):
        for selected, count, state in [([], 5, "skipped"), (["VCC"], 4, "incomplete"),
                                       (["VCC", "LED_K", "LED_A", "GND", "CTRL"], 0, "complete")]:
            job = plan_routing_job(self.base.path, self.base.sha256, selected)
            pub = promote_routing_job(self.base.path, self.base.sha256, job.path, job.sha256,
                                      self.root / str(count))
            result = adapter.validate(pub.path, pub.sha256)
            self.assertIn("review", result)
            self.assertEqual(result["status"], "pass")
            self.assertEqual(result["review"]["open_connections"], count)
            self.assertEqual(result["review"]["routing"], state)
            self.assertEqual(result["review"]["native_drc"], "unverified")
            self.assertEqual(result["review"]["import_eligible"], True)
            self.assertEqual(result["review"]["attempted"], 5 - count)

    def test_unmeasured_pours_require_review(self):
        from fusion_offline.compiler import render
        self.assertTrue(hasattr(render, "review_status"))
        report = json.loads(self.base.read_artifact("report"))
        report["planes"] = {"GND": {"status": "unverified", "unjoined_contact_pairs": 1}}
        self.assertEqual(render.review_status(report)["awaiting_fill"], 1)

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "install Playwright for browser checks")
    def test_local_interactions(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("REVIEW_CHROMIUM"))
            page = browser.new_page(viewport={"width": 1360, "height": 900}, offline=True)
            errors = []
            page.on("pageerror", lambda ex: errors.append(str(ex)))
            page.goto((self.base.path.parent / "index.html").as_uri())
            self.assertEqual(page.locator("#routing-status").count(), 1)
            self.assertIn("5 open", page.inner_text("#routing-status"))
            page.click('button[data-net="VCC"]')
            self.assertTrue(page.locator('#board [data-net="VCC"].hit').count())
            self.assertTrue(page.locator('#schematic [data-net="VCC"].hit').count())
            page.click('#board [data-pad="J1.2"]')
            self.assertTrue(page.locator('#schematic [data-pin].hit[data-net="GND"]').count())
            self.assertFalse(page.locator('#board [data-pad="J1.1"].hit').count())
            page.click('button[value="both"]')
            self.assertAlmostEqual(page.locator("#schematic text").first.evaluate(
                "el => parseFloat(getComputedStyle(el).fontSize)"), 12.8)
            page.select_option("#sheet", "1")
            self.assertIn("Extra", page.inner_text("#sheet"))
            page.click("#zoom-in")
            self.assertNotEqual(page.inner_text("#scale"), "100%")
            page.keyboard.press("0")
            self.assertEqual(page.inner_text("#scale"), "100%")
            page.uncheck('#layers input[value="1"]')
            self.assertFalse(page.locator('#pads [data-layer="1"]').first.is_visible())
            page.uncheck('#layers input[value="16"]')
            self.assertFalse(page.locator('#board [data-pad="J1.2"]').is_visible())
            for width in [320, 768, 1440]:
                page.set_viewport_size({"width": width, "height": 900})
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            self.assertEqual(errors, [])
            browser.close()

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "install Playwright for browser checks")
    def test_comparison_controls_offline(self):
        from playwright.sync_api import sync_playwright
        from fusion_offline.compiler.render import review_model, review_page
        def model(candidate):
            return review_model("Before and after", candidate.read_artifact("board"),
                                candidate.read_artifact("schematic"), json.loads(candidate.read_artifact("report")))
        job = plan_routing_job(self.base.path, self.base.sha256, ["VCC"])
        after = promote_routing_job(self.base.path, self.base.sha256, job.path, job.sha256, self.root / "after")
        report = self.root / "comparison.html"
        report.write_bytes(review_page(model(after), before=model(self.base),
            changes=[{"check": "Copper", "net": "VCC", "status": "added", "x_mm": 6, "y_mm": 10}]))
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("REVIEW_CHROMIUM"))
            page = browser.new_page(offline=True)
            page.goto(report.as_uri())
            page.select_option("#revision", "before")
            self.assertIn("5 open", page.inner_text("#routing-status"))
            page.select_option("#revision", "overlay")
            self.assertIn("4 open", page.inner_text("#routing-status"))
            self.assertTrue(page.locator("#board .added").count())
            self.assertEqual(page.locator("#board #parts text").first.evaluate(
                "el => {el.parentNode.classList.add('removed'); return getComputedStyle(el).stroke}"), "none")
            page.click("button[value=changes]")
            page.click("#items button")
            self.assertEqual(page.locator("#board .marker").count(), 1)
            page.keyboard.press("Escape")
            self.assertEqual(page.locator("#board .marker").count(), 0)
            browser.close()
