import tempfile
import unittest

from tests import ui_fixture

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # optional: the unit tests of the server cover the API without a browser
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "Playwright not installed")
class BrowserSmokeTest(unittest.TestCase):
    def test_select_vm_confirm_a_step(self):
        answers = []

        def main(argv, confirm, ask):
            print("Running step lb-remove:app-lb/web")
            answers.append(confirm("Run step lb-remove:app-lb/web (pool-remove)?"))
            print("Cutover done.")
            return 0
        srv, url = ui_fixture.start(tempfile.mkdtemp(), main)
        try:
            with sync_playwright() as p:
                b = p.chromium.launch()
                pg = b.new_page()
                pg.goto(url)
                self.assertNotIn("t=", pg.url)  # token removed from the address bar
                pg.fill("#rg", "demo-rg")
                pg.click("#rgform button")
                pg.click("tr.vm >> text=app01")
                pg.wait_for_selector("ol.steps li")
                self.assertEqual(pg.locator("ol.steps li").count(), 8)
                self.assertIn("1 min 43 s", pg.inner_text("#pane"))  # source stop to health
                pg.click("button:has-text('Cut over')")
                pg.fill("input[name=check]", "http://10.20.1.50/health")
                pg.click("button:has-text('Start cut over')")
                pg.wait_for_selector("dialog[open]")
                self.assertIn("pool-remove", pg.inner_text("#pdetail"))
                pg.click("#pyes")
                pg.wait_for_selector("text=done (exit 0)")
                self.assertEqual(answers, [True])
                b.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
