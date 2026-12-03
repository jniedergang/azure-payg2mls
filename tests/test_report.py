import json
import tempfile
import unittest
from pathlib import Path
from payg2mls import report


class ReportTest(unittest.TestCase):
    def test_html_and_json(self):
        d = Path(tempfile.mkdtemp())
        h, j = report.write(d, "assess", "Assessment app1", [
            ("Verdict", "rhel-payg"), ("Blockers", ["a <b>"]),
            ("Disks", [{"name": "d1", "lun": 0}]), ("VM", {"size": "D2s"})])
        html = h.read_text()
        self.assertIn("<title>Assessment app1</title>", html)
        self.assertIn("a &lt;b&gt;", html)
        self.assertIn("<th>lun</th>", html)
        self.assertNotIn("http://", html.replace("http://www.w3.org", ""))  # self-contained
        self.assertEqual(json.loads(j.read_text())["sections"]["Verdict"], "rhel-payg")

    def test_non_ascii_under_an_ascii_locale(self):
        # PRETTY_NAME, user names or paths may be non-ASCII; the operator's locale may not be UTF-8
        import os
        import subprocess
        import sys
        d = tempfile.mkdtemp()
        code = ("from payg2mls import report; from payg2mls.state import Run; "
                "report.write(%r, 'x', 'caf\\u00e9', [('OS', 'R\\u00e9dHat')]); "
                "r = Run(%r, 's', 'rg', 'vm'); r.put('os', 'caf\\u00e9'); r.log('caf\\u00e9'); Run(%r, 's', 'rg', 'vm')" % (d, d, d))
        env = dict(os.environ, LC_ALL="C", LANG="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", PYTHONIOENCODING="ascii")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                           cwd=str(Path(report.__file__).parent.parent))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("caf\u00e9", (Path(d) / "x.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
