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

    def _page(self, sections, **kw):
        d = Path(tempfile.mkdtemp())
        h, j = report.write(d, "r", "Report", sections, **kw)
        return h.read_text(), json.loads(j.read_text())

    def test_summary_card(self):
        page, data = self._page([("Blockers", [], "danger")], summary={
            "status": "bad", "label": "Blocked", "facts": [("Cutover path", "direct-ip"), ("Downtime", "120 s")]})
        self.assertIn("pill bad", page)
        self.assertIn("Blocked", page)
        self.assertIn("<dt>Cutover path</dt><dd>direct-ip</dd>", page)
        self.assertEqual(data["summary"]["label"], "Blocked")
        self.assertEqual(data["sections"]["Blockers"], [])

    def test_issue_lists(self):
        page, _ = self._page([("Blockers", ["Pacemaker <cluster>"], "danger"), ("Warnings", [], "warning")])
        self.assertIn("issues danger", page)
        self.assertIn("Pacemaker &lt;cluster&gt;", page)
        self.assertIn("No warnings", page)

    def test_arm_ids_are_shortened_with_the_full_id_on_hover(self):
        arm = "/subscriptions/0000/resourceGroups/rg/providers/Microsoft.Network/networkSecurityGroups/app-nsg"
        page, data = self._page([("Network", [{"nic": "app-nic", "nsg": arm, "public_ip": None}])])
        self.assertIn('<span title="%s">app-nsg</span>' % arm, page)
        self.assertIn("<span class='none'>none</span>", page)
        self.assertEqual(data["sections"]["Network"][0]["nsg"], arm)  # JSON keeps the full value

    def test_child_resource_keeps_its_parent(self):
        pool = "/subscriptions/0/resourceGroups/rg/providers/Microsoft.Network/loadBalancers/app-lb/backendAddressPools/web"
        page, _ = self._page([("Pools", [pool])])
        self.assertIn(">app-lb/web</span>", page)

    def test_pill_text_can_be_set(self):
        page, _ = self._page([], summary={"status": "ok", "pill": "Done", "label": "Cutover complete"})
        self.assertIn("<span class='pill ok'>Done</span>", page)

    def test_checks_keep_fix_lines(self):
        page, _ = self._page([("Checks", [{"status": "fail", "check": "Rights", "detail": "2 commands", "fix": "line1\nline2"},
                                          {"status": "ok", "check": "Python 3.11", "detail": "", "fix": ""}], "checks")])
        self.assertIn("<span class='pill bad'>Fail</span>", page)
        self.assertIn("<pre>line1\nline2</pre>", page)
        self.assertIn("<span class='pill ok'>OK</span>", page)

    def test_details_are_collapsed(self):
        page, _ = self._page([("Rows", [{"a": 1}, {"a": 2}], "details")])
        self.assertIn("<details><summary>Rows <span class='count'>2</span></summary>", page)

    def test_step_timeline(self):
        page, _ = self._page([("Steps", [
            {"step": "attach-disk", "status": "done", "at": "2026-12-03T10:00:00Z", "error": None},
            {"step": "move-ip", "status": "done", "at": "2026-12-03T10:01:05Z", "error": None},
            {"step": "health", "status": "failed", "at": "2026-12-03T10:01:35Z", "error": "HTTP 502"}], "steps")])
        self.assertIn("<ol class='steps'>", page)
        self.assertIn("1 min 5 s", page)
        self.assertIn("30 s", page)
        self.assertIn("HTTP 502", page)
        self.assertIn("pill bad", page)
        self.assertIn("1 min 35 s", page)  # first to last step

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
