import unittest
from payg2mls.azure import Az, AzError
from tests.fakes import FakeRunner, ok, fail


class AzTest(unittest.TestCase):
    def test_json_adds_output_and_subscription(self):
        r = FakeRunner([ok("vm show", {"name": "vm1"})])
        az = Az(runner=r, subscription="sub1")
        self.assertEqual(az.json("vm", "show", "-g", "rg", "-n", "vm1"), {"name": "vm1"})
        self.assertEqual(r.calls[0][:1], ["az"])
        self.assertIn("--subscription", r.calls[0])
        self.assertEqual(r.calls[0][-2:], ["-o", "json"])

    def test_error_code_is_parsed(self):
        r = FakeRunner([fail("nic ip-config update", "PrivateIPAddressIsAllocated", "in use")])
        with self.assertRaises(AzError) as e:
            Az(runner=r).write("network", "nic", "ip-config", "update")
        self.assertEqual(e.exception.code, "PrivateIPAddressIsAllocated")

    def test_dry_run_records_writes_and_runs_reads(self):
        r = FakeRunner([ok("vm show", {"name": "vm1"})])
        printed = []
        az = Az(runner=r, dry_run=True, echo=printed.append)
        az.json("vm", "show")
        self.assertIsNone(az.write("vm", "deallocate", "-n", "vm1"))
        self.assertEqual(len(r.calls), 1)
        self.assertEqual(az.planned, [["az", "vm", "deallocate", "-n", "vm1"]])
        self.assertTrue(printed[0].startswith("[dry-run] az vm deallocate"))

    def test_empty_output_returns_none(self):
        r = FakeRunner([("vm start", 0, "", "")])
        self.assertIsNone(Az(runner=r).write("vm", "start"))

    def test_dry_run_echo_masks_sas_signature(self):
        # Covers a SAS URL passed as a plain argument (not under --scripts, which is
        # fully redacted on its own, see test_dry_run_echo_redacts_script_body).
        printed = []
        az = Az(runner=FakeRunner([]), dry_run=True, echo=printed.append)
        url = "https://acct.blob.core.windows.net/payg2mls/b?sv=2024&sig=SECRETSIG&se=2026"
        az.write("storage", "blob", "show", "--blob-url", url)
        self.assertNotIn("SECRETSIG", printed[0])
        self.assertIn("sig=***", printed[0])
        self.assertIn("SECRETSIG", " ".join(az.planned[0]))

    def test_dry_run_echo_masks_account_key(self):
        printed = []
        az = Az(runner=FakeRunner([]), dry_run=True, echo=printed.append)
        az.write("storage", "container", "create", "--account-name", "acct",
                  "--account-key", "SUPERSECRETKEY==", "-n", "payg2mls")
        self.assertNotIn("SUPERSECRETKEY==", printed[0])
        self.assertIn("***", printed[0])
        self.assertIn("SUPERSECRETKEY==", az.planned[0])

    def test_dry_run_echo_redacts_script_body(self):
        printed = []
        az = Az(runner=FakeRunner([]), dry_run=True, echo=printed.append)
        az.write("vm", "run-command", "invoke", "--scripts", "SUSEConnect -r SECRET123")
        self.assertNotIn("SECRET123", printed[0])
        self.assertIn("<script,", printed[0])
        self.assertIn("SECRET123", " ".join(az.planned[0]))

    def test_error_cmd_redacts_script_body_and_account_key(self):
        r = FakeRunner([fail("run-command invoke", "ScriptFailed", "boom")])
        with self.assertRaises(AzError) as e:
            Az(runner=r).write("vm", "run-command", "invoke", "--scripts", "SUSEConnect -r SECRET123")
        self.assertNotIn("SECRET123", " ".join(e.exception.cmd))


if __name__ == "__main__":
    unittest.main()
