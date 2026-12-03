import runpy
import tempfile
import unittest
from pathlib import Path

DEMO = Path(__file__).resolve().parent.parent / "docs" / "demo" / "make_reports.py"


class DemoTest(unittest.TestCase):
    def test_demo_reports_render(self):
        # the README screenshots come from this script: it must keep working with the report API
        out = Path(tempfile.mkdtemp())
        runpy.run_path(str(DEMO), run_name="demo")["main"](str(out))
        for name in ("assess", "assess-blocked", "compare", "cutover", "doctor"):
            self.assertIn("payg2mls", (out / ("%s.html" % name)).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
