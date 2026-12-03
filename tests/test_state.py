import json
import tempfile
import unittest
from pathlib import Path
from payg2mls.state import Run, mask


class StateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_mask_hides_sas_signature(self):
        s = "https://a.blob.core.windows.net/c/x?sv=2024&sig=AbC%2Fd&se=1"
        self.assertEqual(mask(s), "https://a.blob.core.windows.net/c/x?sv=2024&sig=***&se=1")

    def test_state_persists_and_reloads(self):
        r = Run(self.tmp, "sub", "rg", "vm1")
        r.set_step("detach-disk:data1", "done", disk="data1")
        r.put("target", "vm1-mls")
        again = Run(self.tmp, "sub", "rg", "vm1")
        self.assertEqual(again.step("detach-disk:data1")["status"], "done")
        self.assertEqual(again.get("target"), "vm1-mls")
        self.assertEqual(again.step("missing"), {})

    def test_journal_is_masked_and_timestamped(self):
        r = Run(self.tmp, "sub", "rg", "vm1")
        r.log("upload to https://x/y?sig=SECRET")
        line = (r.dir / "journal.log").read_text().strip()
        self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ")
        self.assertNotIn("SECRET", line)

    def test_run_directories_are_private(self):
        r = Run(self.tmp / "runs", "sub", "rg", "vm1")
        for d in (self.tmp / "runs", self.tmp / "runs" / "sub", self.tmp / "runs" / "sub" / "rg", r.dir):
            self.assertEqual(d.stat().st_mode & 0o777, 0o700, d)

    def test_archive_rollback_moves_steps_plan_services_and_park_ip_to_history(self):
        r = Run(self.tmp, "sub", "rg", "vm1")
        r.set_step("stop-source", "undone")
        r.put("plan", [{"name": "stop-source"}])
        r.put("services", ["httpd"])
        r.put("park_ip", "10.0.0.40")
        r.archive_rollback()
        self.assertEqual(r.state["steps"], {})
        self.assertIsNone(r.get("plan"))
        self.assertIsNone(r.get("services"))
        self.assertIsNone(r.get("park_ip"))
        self.assertEqual(len(r.state["history"]), 1)
        entry = r.state["history"][0]
        self.assertEqual(entry["steps"]["stop-source"]["status"], "undone")
        self.assertEqual(entry["plan"], [{"name": "stop-source"}])
        self.assertEqual(entry["services"], ["httpd"])
        self.assertEqual(entry["park_ip"], "10.0.0.40")
        self.assertRegex(entry["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

        # a reload still sees the archive and the cleared fields
        again = Run(self.tmp, "sub", "rg", "vm1")
        self.assertEqual(again.state["steps"], {})
        self.assertEqual(len(again.state["history"]), 1)

    def test_dir_layout(self):
        r = Run(self.tmp, "sub", "rg", "vm1")
        self.assertEqual(r.dir, self.tmp / "sub" / "rg" / "vm1")
        self.assertTrue(json.loads((r.dir / "state.json").read_text()) == r.state)


if __name__ == "__main__":
    unittest.main()
