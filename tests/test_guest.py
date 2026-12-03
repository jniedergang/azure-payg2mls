import unittest
from pathlib import Path
from payg2mls.azure import Az
from payg2mls.guest import Guest, GuestError, Staging, parse_run_command
from tests.fakes import FakeRunner, ok

def rc_payload(stdout, stderr="", code="ProvisioningState/succeeded"):
    return {"value": [{"code": code, "message": "Enable succeeded: \n[stdout]\n%s\n[stderr]\n%s\n" % (stdout, stderr)}]}


class GuestTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_run_command(rc_payload("a\nb", "w")), ("a\nb", "w"))

    def test_run_returns_stdout(self):
        r = FakeRunner([ok("run-command invoke", rc_payload("hello"))])
        self.assertEqual(Guest(Az(runner=r), "rg").run("vm1", "echo hello"), "hello")
        self.assertIn("RunShellScript", r.calls[0])

    def test_run_raises_on_marker(self):
        r = FakeRunner([ok("run-command invoke", rc_payload("x\nPAYG2MLS_FAIL step", "boom"))])
        with self.assertRaises(GuestError):
            Guest(Az(runner=r), "rg").run("vm1", "false")

    def test_script_is_wrapped_with_fail_marker(self):
        r = FakeRunner([ok("run-command invoke", rc_payload(""))])
        Guest(Az(runner=r), "rg").run("vm1", "true")
        script = r.calls[0][r.calls[0].index("--scripts") + 1]
        self.assertIn("PAYG2MLS_FAIL", script)
        self.assertTrue(script.startswith("set -e"))

    def test_explicit_exit_is_reported_as_failure(self):
        # an 'exit 1' does not fire the ERR trap: the wrapper must still print the marker
        import subprocess
        r = FakeRunner([ok("run-command invoke", rc_payload(""))])
        Guest(Az(runner=r), "rg").run("vm1", "echo before\nexit 3\necho after")
        script = r.calls[0][r.calls[0].index("--scripts") + 1]
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
        self.assertIn("PAYG2MLS_FAIL", out)
        self.assertNotIn("after", out)
        ok_out = subprocess.run(["bash", "-c", script.replace("exit 3", "true")], capture_output=True, text=True).stdout
        self.assertNotIn("PAYG2MLS_FAIL", ok_out)

    def test_error_message_is_masked_and_short(self):
        r = FakeRunner([ok("run-command invoke", rc_payload("x" * 5000 + " https://a/b?sig=SECRET&se=1\nPAYG2MLS_FAIL line 3"))])
        with self.assertRaises(GuestError) as e:
            Guest(Az(runner=r), "rg").run("vm1", "false")
        self.assertNotIn("SECRET", str(e.exception))
        self.assertLess(len(str(e.exception)), 800)

    def test_run_in_dry_run_returns_empty(self):
        az = Az(runner=FakeRunner([]), dry_run=True, echo=lambda *a: None)
        self.assertEqual(Guest(az, "rg").run("vm1", "echo hello"), "")

    def test_fetch_uploads_then_downloads(self):
        sas = "sv=2024-01-01&sig=SECRETSIG&se=2026-01-01"
        r = FakeRunner([ok("storage blob generate-sas", sas),
                        ok("run-command invoke", rc_payload("")),
                        ok("storage blob download", {}), ok("storage blob delete", {})])
        az = Az(runner=r)
        staging = Staging(az, "rg", "francecentral")
        staging.account, staging._key = "acct1", "KEY"
        dest = Path("/tmp/payg2mls-fetch-test.txt")

        result = Guest(az, "rg").fetch("vm1", "/remote/path/file.txt", staging, dest)

        self.assertEqual(result, dest)
        run_call = next(c for c in r.calls if "run-command" in c)
        script = run_call[run_call.index("--scripts") + 1]
        self.assertIn("curl", script)
        self.assertIn("-X PUT", script)
        self.assertIn("/remote/path/file.txt", script)
        self.assertIn("https://acct1.blob.core.windows.net/payg2mls/vm1-file.txt", script)
        self.assertIn("sig=SECRETSIG", script)
        download_call = next(c for c in r.calls if "download" in c)
        self.assertIn("vm1-file.txt", download_call)
        self.assertIn(str(dest), download_call)

    def test_fetch_cleans_guest_files_and_deletes_the_blob(self):
        import subprocess
        r = FakeRunner([ok("storage blob generate-sas", "sig=S"), ok("run-command invoke", rc_payload("")),
                        ok("storage blob download", {}), ok("storage blob delete", {})])
        az = Az(runner=r)
        staging = Staging(az, "rg", "francecentral")
        staging.account, staging._key = "acct1", "KEY"
        Guest(az, "rg").fetch("vm1", "/var/tmp/x.tgz", staging, Path("/tmp/payg2mls-fetch-test2"), cleanup="rm -f /var/tmp/x.tgz")
        script = next(c for c in r.calls if "run-command" in c)
        script = script[script.index("--scripts") + 1]
        self.assertLess(script.index("curl"), script.index("rm -f /var/tmp/x.tgz"))
        self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True).returncode, 0)
        kinds = [c[3] for c in r.calls if c[1] == "storage"]
        self.assertEqual(kinds, ["generate-sas", "download", "delete"])
        delete = r.calls[-1]
        self.assertIn("vm1-x.tgz", delete)


class StagingTest(unittest.TestCase):
    def test_ensure_creates_tagged_account_and_container(self):
        r = FakeRunner([ok("storage account list", []), ok("storage account create", {}),
                        ok("storage account keys list", [{"value": "K"}]), ok("storage container create", {})])
        s = Staging(Az(runner=r), "rg", "francecentral")
        s.ensure()
        create = [c for c in r.calls if "create" in c and "account" in c][0]
        self.assertIn("purpose=payg2mls", create)
        self.assertTrue(s.account.startswith("payg2mls"))

    def test_dry_run_never_reads_back_uncreated_account(self):
        r = FakeRunner([ok("storage account list", [])])
        s = Staging(Az(runner=r, dry_run=True, echo=lambda m: None), "rg", "francecentral")
        self.assertTrue(s.ensure(confirm=lambda m: True))
        self.assertFalse(any("keys" in c for c in r.calls))

    def test_reuses_existing_account(self):
        r = FakeRunner([ok("storage account list", [{"name": "payg2mlsabc", "tags": {"purpose": "payg2mls"}}]),
                        ok("storage account keys list", [{"value": "K"}]), ok("storage container create", {})])
        s = Staging(Az(runner=r), "rg", "francecentral")
        s.ensure()
        self.assertEqual(s.account, "payg2mlsabc")

    def test_ensure_confirms_before_creating_new_account(self):
        r = FakeRunner([ok("storage account list", []), ok("storage account create", {}),
                        ok("storage account keys list", [{"value": "K"}]), ok("storage container create", {})])
        s = Staging(Az(runner=r), "rg", "francecentral")
        asked = []
        self.assertTrue(s.ensure(confirm=lambda msg: asked.append(msg) or True))
        self.assertEqual(len(asked), 1)
        self.assertIn(s.account, asked[0])
        self.assertIn("rg", asked[0])

    def test_ensure_refused_confirmation_creates_nothing(self):
        r = FakeRunner([ok("storage account list", [])])
        s = Staging(Az(runner=r), "rg", "francecentral")
        self.assertFalse(s.ensure(confirm=lambda msg: False))
        self.assertEqual(r.calls, [c for c in r.calls if "list" in c])  # only the read happened

    def test_ensure_does_not_confirm_when_account_already_exists(self):
        r = FakeRunner([ok("storage account list", [{"name": "payg2mlsabc", "tags": {"purpose": "payg2mls"}}]),
                        ok("storage account keys list", [{"value": "K"}]), ok("storage container create", {})])
        s = Staging(Az(runner=r), "rg", "francecentral")
        asked = []
        self.assertTrue(s.ensure(confirm=lambda msg: asked.append(msg) or True))
        self.assertEqual(asked, [])

    def test_upload_url_shape(self):
        r = FakeRunner([ok("storage blob generate-sas", "sv=2024-01-01&sig=ABC")])
        s = Staging(Az(runner=r), "rg", "francecentral")
        s.account, s._key = "acct1", "KEY"
        url = s.upload_url("blobname")
        self.assertEqual(url, "https://acct1.blob.core.windows.net/payg2mls/blobname?sv=2024-01-01&sig=ABC")

    def test_download_fetches_blob_to_dest(self):
        r = FakeRunner([ok("storage blob download", {})])
        s = Staging(Az(runner=r), "rg", "francecentral")
        s.account, s._key = "acct1", "KEY"
        dest = Path("/tmp/payg2mls-download-test.txt")
        s.download("blobname", dest)
        call = r.calls[0]
        self.assertIn("storage", call)
        self.assertIn("download", call)
        self.assertIn("blobname", call)
        self.assertIn(str(dest), call)

    def test_delete_removes_tagged_account(self):
        r = FakeRunner([ok("storage account delete", {})])
        s = Staging(Az(runner=r), "rg", "francecentral")
        s.account = "acct1"
        s.delete()
        self.assertEqual(len(r.calls), 1)
        self.assertIn("--yes", r.calls[0])
        self.assertIn("acct1", r.calls[0])

    def test_delete_without_ensure_does_nothing(self):
        r = FakeRunner([])
        s = Staging(Az(runner=r), "rg", "francecentral")
        s.delete()
        self.assertEqual(r.calls, [])


if __name__ == "__main__":
    unittest.main()
