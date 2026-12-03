import json
import contextlib
import io
import json as jsonlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from payg2mls import cli
from payg2mls.azure import Az
from payg2mls.guest import GuestError
from payg2mls.state import Run
from tests.fakes import FakeRunner, ok


def rc_payload(stdout="", stderr="", code="ProvisioningState/succeeded"):
    return {"value": [{"code": code, "message": "Enable succeeded: \n[stdout]\n%s\n[stderr]\n%s\n" % (stdout, stderr)}]}


def az_factory(runner):
    return lambda a: Az(runner=runner, subscription=a.subscription, dry_run=a.dry_run, echo=lambda *a_: None)


def az_call_bag():
    """Enough fake az responses to drive one full pass of the direct-IP cutover plan
    built from FACTS/TARGET below, forward or backward (same call kinds either way)."""
    # the handlers read the current state first: the disk is attached when detached and
    # detached when attached, the IP configurations never hold the wanted address yet
    nic = {"ipConfigurations": [{"name": n, "privateIPAddress": "10.9.9.9", "privateIPAllocationMethod": "Dynamic"}
                                for n in ("ipc1", "ipc2")]}
    attached = {"storageProfile": {"dataDisks": [{"name": "d1", "managedDisk": {"id": "/x/d1"}}]}}
    return ([ok("run-command invoke", rc_payload("")) for _ in range(4)] +
            [ok("vm show", attached), ok("vm disk detach", {}),
             ok("vm show", {"storageProfile": {"dataDisks": []}}), ok("vm disk attach", {}),
             ok("nic show", nic), ok("ip-config update", {}), ok("nic show", nic), ok("ip-config update", {})])


FACTS = {"vm": {"name": "app1", "id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/app1"},
         "data_disks": [{"id": "/x/d1", "name": "d1", "lun": 0, "caching": "None"}],
         "nics": [{"id": "/x/nic1", "name": "nic1", "rg": "rg",
                   "ipconfigs": [{"name": "ipc1", "private_ip": "10.0.0.50", "allocation": "Static",
                                  "public_ip_id": None, "lb_pools": [], "nat_rules": [], "appgw_pools": []}]}],
         "appgw_ip_pools": [], "location": "francecentral"}
TARGET = {"name": "app1-mls", "nic_id": "/x/nic2", "nic_name": "nic2", "nic_rg": "rg", "ipconfig": "ipc2",
          "private_ip": "10.0.0.41"}
ASSESSMENT = {"verdict": "rhel-payg", "el_major": 9, "mls_offer": "suse-mls-9-byos", "path": "direct-ip",
              "blockers": [], "warnings": [], "estimate_s": 210, "summary": {}}


def seed_run(run_dir):
    run = Run(Path(run_dir), "s", "rg", "app1")
    run.put("facts", FACTS)
    run.put("target", TARGET)
    run.put("assessment", ASSESSMENT)
    return run


class StepRowsTest(unittest.TestCase):
    def test_rows_follow_the_time_order_not_the_name_order(self):
        run = seed_run(tempfile.mkdtemp())
        run.state["steps"] = {"attach:d": {"status": "undone", "at": "2026-12-03T14:18:16Z"},
                              "deallocate-source": {"status": "undone", "at": "2026-12-03T14:17:35Z"},
                              "start-target": {"status": "undone", "at": "2026-12-03T14:14:19Z"},
                              "health": {"status": "pending"}}
        self.assertEqual([r["step"] for r in cli._steps_rows(run)], ["start-target", "deallocate-source", "attach:d", "health"])


class CliTest(unittest.TestCase):
    def test_usage_error(self):
        with self.assertRaises(SystemExit) as e:
            cli.main(["assess"])
        self.assertEqual(e.exception.code, 2)

    def test_vm_must_be_rg_slash_name(self):
        self.assertEqual(cli.main(["assess", "--vm", "nogroup", "--run-dir", tempfile.mkdtemp()]), 2)

    def test_cutover_requires_target(self):
        rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", tempfile.mkdtemp(), "--subscription", "s"],
                      az_factory=lambda a: None)
        self.assertEqual(rc, 1)

    def test_confirm_yes_flag(self):
        self.assertTrue(cli.make_confirm(True)("anything?"))


class DryRunIsolationTest(unittest.TestCase):
    """Finding 1: a --dry-run invocation must not leave state a later real run reads back."""

    def test_dry_run_then_real_cutover(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)

        dry_runner = FakeRunner([])
        rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                       "--yes", "--dry-run", "--services", "httpd", "--park-ip", "10.0.0.40"],
                      az_factory=az_factory(dry_runner))
        self.assertEqual(rc, 0)
        self.assertEqual(dry_runner.calls, [])  # dry-run touched no real resource

        # the real run directory must be untouched by the dry run
        after_dry = Run(Path(run_dir), "s", "rg", "app1")
        self.assertEqual(after_dry.state["steps"], {})
        self.assertIsNone(after_dry.get("services"))

        real_runner = FakeRunner(az_call_bag())
        rc2 = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                        "--yes", "--services", "httpd", "--park-ip", "10.0.0.40"],
                       az_factory=az_factory(real_runner))
        self.assertEqual(rc2, 0)
        self.assertTrue(real_runner.calls)  # the real run actually drove az this time

        final = Run(Path(run_dir), "s", "rg", "app1")
        self.assertEqual(final.step("health")["status"], "done")


class DryRunCleanupTest(unittest.TestCase):
    def test_dry_run_throwaway_copy_is_removed(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        before = set(Path(tempfile.gettempdir()).glob("payg2mls-dryrun-*"))
        cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                  "--yes", "--dry-run", "--services", "httpd", "--park-ip", "10.0.0.40"],
                 az_factory=az_factory(FakeRunner([])))
        after = set(Path(tempfile.gettempdir()).glob("payg2mls-dryrun-*"))
        self.assertEqual(after - before, set())


def cut_over(run_dir):
    seed_run(run_dir)
    rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                   "--yes", "--services", "httpd", "--park-ip", "10.0.0.40"], az_factory=az_factory(FakeRunner(az_call_bag())))
    assert rc == 0


def retire_live(vm):
    """vm show, then the source NIC and the gateways: free of any pool and service IP."""
    nic = {"ipConfigurations": [{"name": "ipc1", "privateIPAddress": "10.0.0.40"}]}
    return [ok("vm show", vm), ok("network nic show", nic), ok("application-gateway list", [])]


class RetireDataDisksTest(unittest.TestCase):
    def test_attached_data_disks_exit_3_without_traceback(self):
        run_dir = tempfile.mkdtemp()
        cut_over(run_dir)
        r = FakeRunner([ok("vm show", {"storageProfile": {"dataDisks": [{"lun": 0}], "osDisk": {}},
                                       "networkProfile": {"networkInterfaces": []}})])
        rc = cli.main(["retire-source", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                      az_factory=az_factory(r))
        self.assertEqual(rc, 3)


class CreateTargetDryRunTest(unittest.TestCase):
    """Finding 2: create-target --dry-run must not read back a VM that was never created."""

    def test_dry_run_does_not_store_target(self):
        run_dir = tempfile.mkdtemp()
        run = Run(Path(run_dir), "s", "rg", "app1")
        run.put("facts", {"vm": {"name": "app1", "resourceGroup": "rg"}, "location": "francecentral",
                          "size": "Standard_D2s_v5", "zone": None, "security_type": "Standard",
                          "subnet_id": "/subscriptions/s/resourceGroups/net/providers/Microsoft.Network/virtualNetworks/v/subnets/s1"})
        run.put("assessment", ASSESSMENT)
        runner = FakeRunner([ok("vm image list", [{"version": "2026.11.10",
                                                   "urn": "susellc:suse-mls-9-byos:gen2:2026.11.10"}])])
        key = Path(tempfile.mkdtemp()) / "k.pub"
        key.write_text("ssh-ed25519 AAAA test")
        rc = cli.main(["create-target", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                       "--yes", "--dry-run", "--park-ip", "10.0.0.41", "--ssh-key", str(key)],
                      az_factory=az_factory(runner))
        self.assertEqual(rc, 0)
        self.assertIsNone(Run(Path(run_dir), "s", "rg", "app1").get("target"))
        self.assertEqual([c for c in runner.calls if "vm" in c and "show" in c], [])


class CutoverBlockersRecheckTest(unittest.TestCase):
    """Finding 3: cutover must refuse when the recorded assessment carries blockers."""

    def test_cutover_refuses_when_assessment_has_blockers(self):
        run_dir = tempfile.mkdtemp()
        run = Run(Path(run_dir), "s", "rg", "app1")
        run.put("facts", FACTS)
        run.put("target", TARGET)
        run.put("assessment", dict(ASSESSMENT, blockers=["Pacemaker cluster detected"]))
        rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes",
                       "--services", "httpd", "--park-ip", "10.0.0.40"], az_factory=az_factory(FakeRunner([])))
        self.assertEqual(rc, 1)


class ResumeLockTest(unittest.TestCase):
    """Finding 4: rollback (and a resumed cutover) must use the recorded services/park-ip."""

    def test_cutover_resume_refuses_different_services(self):
        run_dir = tempfile.mkdtemp()
        run = seed_run(run_dir)
        run.put("services", ["httpd"])
        run.put("park_ip", "10.0.0.40")
        run.set_step("stop-source", "done", kind="stop-unmount", args={})
        rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes",
                       "--services", "other"], az_factory=az_factory(FakeRunner([])))
        self.assertEqual(rc, 2)

    def test_cutover_resume_accepts_matching_or_omitted_args(self):
        run_dir = tempfile.mkdtemp()
        run = seed_run(run_dir)
        run.put("services", ["httpd"])
        run.put("park_ip", "10.0.0.40")
        run.set_step("stop-source", "done", kind="stop-unmount", args={})
        runner = FakeRunner(az_call_bag())
        rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                      az_factory=az_factory(runner))
        self.assertEqual(rc, 0)

    def test_rollback_refuses_different_park_ip(self):
        run_dir = tempfile.mkdtemp()
        run = seed_run(run_dir)
        run.put("services", ["httpd"])
        run.put("park_ip", "10.0.0.40")
        run.set_step("stop-source", "done", kind="stop-unmount", args={})
        rc = cli.main(["rollback", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes",
                       "--park-ip", "10.0.0.99"], az_factory=az_factory(FakeRunner([])))
        self.assertEqual(rc, 2)

    def test_cutover_direct_ip_needs_one_parking_ip_per_ip_configuration(self):
        run_dir = tempfile.mkdtemp()
        run = seed_run(run_dir)
        f = json.loads(json.dumps(FACTS))
        f["nics"][0]["ipconfigs"].append(dict(f["nics"][0]["ipconfigs"][0], name="ipc2"))
        run.put("facts", f)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes",
                           "--services", "httpd", "--park-ip", "10.0.0.40"], az_factory=az_factory(FakeRunner([])))
        self.assertEqual(rc, 2)
        self.assertIn("2 IP configurations", err.getvalue())

    def test_rollback_without_steps_refuses(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        rc = cli.main(["rollback", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                      az_factory=az_factory(FakeRunner([])))
        self.assertEqual(rc, 1)


class CutoverRollbackRoundTripTest(unittest.TestCase):
    """Finding 8: a full cutover then rollback with a fake runner and hand-built state."""

    def test_cutover_then_rollback(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)

        cutover_runner = FakeRunner(az_call_bag())
        rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                       "--yes", "--services", "httpd", "--park-ip", "10.0.0.40"],
                      az_factory=az_factory(cutover_runner))
        self.assertEqual(rc, 0)
        run = Run(Path(run_dir), "s", "rg", "app1")
        self.assertEqual(run.step("health")["status"], "done")
        self.assertEqual(run.get("services"), ["httpd"])
        self.assertEqual(run.get("park_ip"), "10.0.0.40")
        self.assertTrue(run.get("plan_path"))

        rollback_runner = FakeRunner(az_call_bag())
        rc2 = cli.main(["rollback", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                       az_factory=az_factory(rollback_runner))
        self.assertEqual(rc2, 0)
        run2 = Run(Path(run_dir), "s", "rg", "app1")
        self.assertEqual(run2.step("stop-source")["status"], "undone")
        self.assertEqual(run2.step("health")["status"], "done")  # no undo_kind: stays done


class RetireSourceRefusalTest(unittest.TestCase):
    """Finding 8: retire-source refuses without touching the VM."""

    VM = {"storageProfile": {"osDisk": {"managedDisk": {"id": "/x/os1"}}, "dataDisks": []},
          "networkProfile": {"networkInterfaces": [{"id": "/x/nic1"}]}}

    def test_retire_source_refusal(self):
        run_dir = tempfile.mkdtemp()
        cut_over(run_dir)
        runner = FakeRunner(retire_live(self.VM))
        rc = cli.main(["retire-source", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s"],
                      az_factory=az_factory(runner), confirm=lambda m: False)
        self.assertEqual(rc, 1)
        self.assertEqual([c for c in runner.calls if "deallocate" in c or "delete" in c], [])


class StagingConfirmationTest(unittest.TestCase):
    """Finding 5: assess must confirm before creating a new staging storage account."""

    VM = {"id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/app1",
          "name": "app1", "location": "francecentral", "hardwareProfile": {"vmSize": "Standard_D2s_v5"},
          "storageProfile": {"osDisk": {"managedDisk": {"id": "/x/os1"}, "name": "app1_OsDisk"},
                             "imageReference": {"publisher": "RedHat", "sku": "9-lvm"}},
          "networkProfile": {"networkInterfaces": [
              {"id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/nic1"}]}}
    NIC = {"id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/nic1", "name": "nic1",
           "ipConfigurations": [{"name": "ipc1", "privateIPAddress": "10.0.0.50",
                                 "privateIPAllocationMethod": "Static", "subnet": {"id": "/x/subnet"}}]}

    def test_assess_refuses_without_confirmation_for_new_staging_account(self):
        run_dir = tempfile.mkdtemp()
        runner = FakeRunner([ok("vm show", self.VM), ok("network nic show", self.NIC),
                             ok("application-gateway list", []), ok("storage account list", [])])
        rc = cli.main(["assess", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s"],
                      az_factory=az_factory(runner), confirm=lambda m: False)
        self.assertEqual(rc, 1)
        self.assertEqual([c for c in runner.calls if "storage" in c and "create" in c], [])

    def test_assess_yes_flag_creates_staging_account(self):
        run_dir = tempfile.mkdtemp()
        runner = FakeRunner([ok("vm show", self.VM), ok("network nic show", self.NIC),
                             ok("application-gateway list", []), ok("storage account list", []),
                             ok("storage account create", {}), ok("storage account keys list", [{"value": "K"}]),
                             ok("storage container create", {})])
        # Stub the guest inventory round-trip (its own concern, unit-tested elsewhere) so
        # this test stays focused on the staging-account confirmation added by this fix.
        fake_inv_dir = Path(tempfile.mkdtemp())
        for fname, content in (("os-release", "SUSE"), ("version-id", "9.6"), ("packages", ""),
                               ("units-enabled", ""), ("users", ""), ("groups", ""), ("fstab", "")):
            (fake_inv_dir / fname).write_text(content)
        repo_ok = {"status": "ok", "findings": [], "repos": [], "registration": []}
        with mock.patch("payg2mls.inventory.collect", return_value=fake_inv_dir), \
                mock.patch("payg2mls.repos.check", return_value=repo_ok):
            rc = cli.main(["assess", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                          az_factory=az_factory(runner))
        self.assertEqual(rc, 0)
        self.assertTrue([c for c in runner.calls if "storage" in c and "account" in c and "create" in c])

    def test_assess_reports_repository_findings_as_warnings(self):
        run_dir = tempfile.mkdtemp()
        runner = FakeRunner([ok("vm show", self.VM), ok("network nic show", self.NIC), ok("application-gateway list", []),
                             ok("storage account list", [{"name": "payg2mlsx", "tags": {"purpose": "payg2mls"}}]),
                             ok("storage account keys list", [{"value": "K"}]), ok("storage container create", {})])
        fake_inv_dir = Path(tempfile.mkdtemp())
        for fname, content in (("os-release", "SUSE"), ("version-id", "9.6"), ("packages", ""),
                               ("units-enabled", ""), ("users", ""), ("groups", ""), ("fstab", "")):
            (fake_inv_dir / fname).write_text(content)
        out = "version 9.6\nrepo rhel-9-baseos ok rhui.example\n"
        with mock.patch("payg2mls.inventory.collect", return_value=fake_inv_dir), \
                mock.patch("payg2mls.guest.Guest.run", return_value=out):
            cli.main(["assess", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                     az_factory=az_factory(runner))
        a = json.loads(next(Path(run_dir).rglob("state.json")).read_text())["data"]["assessment"]
        self.assertTrue(any(w.startswith("Repositories: no SUSE Liberty Linux / MLS repository for EL9") for w in a["warnings"]))
        self.assertTrue(any("not registered" in w for w in a["warnings"]))


class ErrorMaskingTest(unittest.TestCase):
    """Finding 6: an AzError/GuestError message printed on stderr must be masked."""

    class RaisingAz:
        dry_run = False

        def json(self, *a, **kw):
            raise GuestError("boom https://x/y?sig=SECRETVALUE&se=1")

        def write(self, *a, **kw):
            raise GuestError("boom https://x/y?sig=SECRETVALUE&se=1")

    def test_error_message_is_masked_on_stderr(self):
        run_dir = tempfile.mkdtemp()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = cli.main(["billing", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                           "--since", "2026-01-01"], az_factory=lambda a: self.RaisingAz())
        self.assertEqual(rc, 3)
        out = buf.getvalue()
        self.assertNotIn("SECRETVALUE", out)
        self.assertIn("sig=***", out)


class JsonOutputTest(unittest.TestCase):
    """Finding 7: cutover/rollback/retire-source/prepare print valid JSON on stdout."""

    def test_cutover_json_output_is_valid_json_on_stdout(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        runner = FakeRunner(az_call_bag())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                           "--yes", "--json", "--services", "httpd", "--park-ip", "10.0.0.40"],
                          az_factory=az_factory(runner))
        self.assertEqual(rc, 0)
        payload = jsonlib.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertIn("report", payload)
        self.assertIn("estimated_downtime_s", payload)

    def test_rollback_json_output_is_valid_json_on_stdout(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                       "--yes", "--services", "httpd", "--park-ip", "10.0.0.40"],
                      az_factory=az_factory(FakeRunner(az_call_bag())))
        self.assertEqual(rc, 0)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc2 = cli.main(["rollback", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                            "--yes", "--json"], az_factory=az_factory(FakeRunner(az_call_bag())))
        self.assertEqual(rc2, 0)
        payload = jsonlib.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertIn("report", payload)

    def test_retire_source_json_output_is_valid_json_on_stdout(self):
        run_dir = tempfile.mkdtemp()
        vm = {"storageProfile": {"osDisk": {"managedDisk": {"id": "/x/os1"}}, "dataDisks": []},
              "networkProfile": {"networkInterfaces": [{"id": "/x/nic1"}]}}
        cut_over(run_dir)
        runner = FakeRunner(retire_live(vm) + [ok("vm deallocate", {}), ok("vm delete", {}),
                                               ok("disk delete", {}), ok("network nic", {})])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["retire-source", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                           "--yes", "--json"], az_factory=az_factory(runner))
        self.assertEqual(rc, 0)
        payload = jsonlib.loads(out.getvalue())
        self.assertTrue(payload["ok"])

    def test_prepare_json_output_is_valid_json_on_stdout(self):
        run_dir = tempfile.mkdtemp()
        run = Run(Path(run_dir), "s", "rg", "app1")
        diff = {"packages_added": [], "groups": [], "users": [], "cron": [], "sysctl": [], "firewall": [],
                "fstab": [], "units": [], "etc_files": [], "system_users": [], "ports": [], "image_packages": 0}
        run.put("diff", diff)
        run.put("target", TARGET)
        runner = FakeRunner([ok("run-command invoke", rc_payload(""))])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["prepare", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                           "--yes", "--json"], az_factory=az_factory(runner))
        self.assertEqual(rc, 0)
        payload = jsonlib.loads(out.getvalue())
        self.assertIn("script", payload)
        self.assertIn("manual", payload)


class ConfirmPromptStreamTest(unittest.TestCase):
    """Finding 7: the interactive confirmation prompt must go to stderr, not stdout."""

    def test_confirm_prompt_goes_to_stderr_not_stdout(self):
        import builtins

        run_dir = tempfile.mkdtemp()
        vm = {"storageProfile": {"osDisk": {"managedDisk": {"id": "/x/os1"}}, "dataDisks": []},
              "networkProfile": {"networkInterfaces": [{"id": "/x/nic1"}]}}
        cut_over(run_dir)
        runner = FakeRunner(retire_live(vm))
        out, err = io.StringIO(), io.StringIO()
        orig_input = builtins.input
        builtins.input = lambda: "n"
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(["retire-source", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s"],
                              az_factory=az_factory(runner))
        finally:
            builtins.input = orig_input
        self.assertEqual(rc, 1)
        self.assertIn("Deallocate", err.getvalue())
        self.assertNotIn("Deallocate", out.getvalue())


if __name__ == "__main__":
    unittest.main()


class AdoptTargetCliTest(unittest.TestCase):
    def test_adopt_stores_target_without_park_ip(self):
        run_dir = tempfile.mkdtemp()
        run = Run(Path(run_dir), "s", "rg", "app1")
        run.put("facts", {"vm": {"name": "app1"}, "location": "francecentral", "subnet_id": "/x/subnets/s1"})
        run.put("assessment", ASSESSMENT)
        nic = {"id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/mls1VMNic",
               "name": "mls1VMNic", "ipConfigurations": [{"name": "ipc", "privateIPAddress": "10.0.0.41",
                                                         "subnet": {"id": "/X/SUBNETS/S1"}}]}
        r = FakeRunner([ok("vm show", {"storageProfile": {}, "networkProfile": {"networkInterfaces": [{"id": nic["id"]}]}}),
                        ok("network nic show", nic)])
        rc = cli.main(["create-target", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                       "--adopt", "mls1"], az_factory=az_factory(r))
        self.assertEqual(rc, 0)
        self.assertEqual(Run(Path(run_dir), "s", "rg", "app1").get("target")["name"], "mls1")

    def test_park_ip_required_without_adopt(self):
        run_dir = tempfile.mkdtemp()
        run = Run(Path(run_dir), "s", "rg", "app1")
        run.put("facts", {"vm": {"name": "app1"}, "location": "francecentral", "subnet_id": "/x/subnets/s1"})
        run.put("assessment", ASSESSMENT)
        rc = cli.main(["create-target", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s"],
                      az_factory=az_factory(FakeRunner([])))
        self.assertEqual(rc, 2)


class MainErrorHandlingTest(unittest.TestCase):
    DIFF = {"packages_added": [], "groups": [], "users": [], "cron": [], "sysctl": [], "firewall": [],
            "fstab": [], "units": [], "etc_files": [], "system_users": [], "ports": [], "image_packages": 0}

    class RaisingAz:
        dry_run = False

        def __init__(self, exc):
            self.exc = exc

        def json(self, *a, **kw):
            raise self.exc

        write = json

    def _billing(self, exc):
        run_dir = tempfile.mkdtemp()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["billing", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                           "--since", "2026-01-01"], az_factory=lambda a: self.RaisingAz(exc))
        journal = (Path(run_dir) / "s" / "rg" / "app1" / "journal.log").read_text()
        return rc, err.getvalue(), journal

    def test_value_and_key_errors_exit_3_with_journal(self):
        for exc in (ValueError("bad value"), KeyError("properties")):
            rc, err, journal = self._billing(exc)
            self.assertEqual(rc, 3)
            self.assertIn("error:", err)
            self.assertIn("error:", journal)

    def test_interrupt_exits_130_with_journal(self):
        rc, err, journal = self._billing(KeyboardInterrupt())
        self.assertEqual(rc, 130)
        self.assertIn("interrupted", journal)

    def test_sigterm_is_handled_like_an_interrupt(self):
        import os
        import signal

        class Killing(self.RaisingAz):
            def json(self, *a, **kw):
                os.kill(os.getpid(), signal.SIGTERM)

        before = signal.getsignal(signal.SIGTERM)
        run_dir = tempfile.mkdtemp()
        with contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main(["billing", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                           "--since", "2026-01-01"], az_factory=lambda a: Killing(None))
        self.assertEqual(rc, 130)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_no_terminal_for_confirmation_exits_1(self):
        run_dir = tempfile.mkdtemp()
        run = Run(Path(run_dir), "s", "rg", "app1")
        run.put("diff", self.DIFF)
        run.put("target", TARGET)

        def no_tty(msg):
            raise EOFError()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["prepare", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s"],
                          az_factory=az_factory(FakeRunner([])), confirm=no_tty)
        self.assertEqual(rc, 1)
        self.assertIn("--yes", err.getvalue())


class PersistedPlanTest(unittest.TestCase):
    """I3: resume and rollback use the plan recorded at the first cutover run."""

    def _cutover(self, run_dir):
        rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                       "--yes", "--services", "httpd", "--park-ip", "10.0.0.40"],
                      az_factory=az_factory(FakeRunner(az_call_bag())))
        self.assertEqual(rc, 0)

    def test_plan_is_persisted(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        self._cutover(run_dir)
        plan = Run(Path(run_dir), "s", "rg", "app1").get("plan")
        self.assertEqual(plan[0]["name"], "stop-source")
        self.assertEqual(set(plan[0]), {"name", "kind", "args", "undo_kind", "undo_args"})

    def test_rollback_after_reassess_uses_original_plan(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        self._cutover(run_dir)
        run = Run(Path(run_dir), "s", "rg", "app1")
        # a forced re-assess after the cutover sees another world: no data disk, other NIC
        changed = jsonlib.loads(jsonlib.dumps(FACTS))
        changed["data_disks"] = []
        changed["nics"][0]["name"] = "other-nic"
        run.put("facts", changed)
        runner = FakeRunner(az_call_bag())
        rc = cli.main(["rollback", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                      az_factory=az_factory(runner))
        self.assertEqual(rc, 0)
        line = "\n".join(" ".join(c) for c in runner.calls)
        self.assertIn("vm disk attach", line)
        self.assertIn("-n nic1", line)
        self.assertNotIn("other-nic", line)

    def test_legacy_run_with_unknown_step_names_is_refused(self):
        run_dir = tempfile.mkdtemp()
        run = seed_run(run_dir)
        run.put("services", ["httpd"])
        run.put("park_ip", "10.0.0.40")
        run.set_step("lb-add:be", "done", kind="pool-add", args={})  # pre-I6 name, no persisted plan
        runner = FakeRunner([])
        with contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main(["rollback", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                          az_factory=az_factory(runner))
        self.assertEqual((rc, runner.calls), (3, []))

    def test_assess_and_create_target_refuse_after_cutover_without_force(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        self._cutover(run_dir)
        for cmd in (["assess"], ["create-target", "--park-ip", "10.0.0.42"]):
            runner = FakeRunner([])
            with contextlib.redirect_stderr(io.StringIO()):
                rc = cli.main(cmd + ["--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                              az_factory=az_factory(runner))
            self.assertEqual(rc, 1)
            self.assertEqual(runner.calls, [])


class CutoverArgsTest(unittest.TestCase):
    """I12 and minor: --check is validated at parse time and required (or --no-check);
    --services is required when data disks move."""

    def _cutover(self, *extra):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                rc = cli.main(["cutover", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                               "--yes", "--park-ip", "10.0.0.40"] + list(extra), az_factory=az_factory(FakeRunner([])))
            except SystemExit as e:
                rc = e.code
        return rc, err.getvalue()

    def test_bad_check_syntax_exits_2_at_parse_time(self):
        for bad in ("tcp:host", "tcp:host:http", "ftp://x", "http://", "host:80"):
            rc, err = self._cutover("--services", "httpd", "--check", bad)
            self.assertEqual(rc, 2, bad)

    def test_check_or_no_check_is_required(self):
        rc, err = self._cutover("--services", "httpd")
        self.assertEqual(rc, 2)
        self.assertIn("--no-check", err)

    def test_services_required_with_data_disks(self):
        rc, err = self._cutover("--no-check")
        self.assertEqual(rc, 2)
        self.assertIn("--services", err)


class RollbackHealthTest(unittest.TestCase):
    def _rollback(self, healthy):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                  "--yes", "--services", "httpd", "--park-ip", "10.0.0.40"], az_factory=az_factory(FakeRunner(az_call_bag())))
        out = io.StringIO()
        with mock.patch("payg2mls.health.check", return_value=healthy) as chk, contextlib.redirect_stdout(out):
            rc = cli.main(["rollback", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes",
                           "--json", "--check", "tcp:10.0.0.50:80"], az_factory=az_factory(FakeRunner(az_call_bag())))
        return rc, jsonlib.loads(out.getvalue()), chk

    def test_rollback_checks_the_source_health(self):
        rc, payload, chk = self._rollback(True)
        self.assertEqual(rc, 0)
        self.assertTrue(payload["health"])
        self.assertEqual(chk.call_args[0][0], "tcp:10.0.0.50:80")

    def test_rollback_reports_unhealthy_source(self):
        rc, payload, _ = self._rollback(False)
        self.assertEqual(rc, 1)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["health"])


class FreshAfterFullRollbackTest(unittest.TestCase):
    """Finding: once a cutover is fully rolled back, the run must behave as fresh so a new
    target and a new cutover with other --services/--park-ip use what is current now,
    instead of resuming the stale recorded plan."""

    def test_cutover_after_full_rollback_uses_the_new_target(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        rc = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                       "--yes", "--services", "httpd", "--park-ip", "10.0.0.40"],
                      az_factory=az_factory(FakeRunner(az_call_bag())))
        self.assertEqual(rc, 0)

        rc2 = cli.main(["rollback", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                       az_factory=az_factory(FakeRunner(az_call_bag())))
        self.assertEqual(rc2, 0)

        # the previous cutover is fully rolled back: the refusal must not tell the operator
        # to roll back first, since that already happened
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc3 = cli.main(["assess", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                           az_factory=az_factory(FakeRunner([])))
        self.assertEqual(rc3, 1)
        self.assertNotIn("roll back or finish first", err.getvalue())
        self.assertIn("--force", err.getvalue())

        # facts predate --adopt's subnet_id requirement in this fixture: add it, as a real
        # `assess --force` would when it re-reads the VM
        run = Run(Path(run_dir), "s", "rg", "app1")
        f = run.get("facts")
        f["subnet_id"] = "/x/subnets/s1"
        run.put("facts", f)

        new_nic = {"id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/newNic",
                   "name": "newNic", "ipConfigurations": [{"name": "ipc2", "privateIPAddress": "10.0.0.77",
                                                           "subnet": {"id": "/x/subnets/s1"}}]}
        adopt_runner = FakeRunner([ok("vm show", {"storageProfile": {},
                                                  "networkProfile": {"networkInterfaces": [{"id": new_nic["id"]}]}}),
                                   ok("network nic show", new_nic)])
        rc4 = cli.main(["create-target", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes",
                        "--adopt", "newtarget2", "--force"], az_factory=az_factory(adopt_runner))
        self.assertEqual(rc4, 0)
        self.assertEqual(Run(Path(run_dir), "s", "rg", "app1").get("target")["nic_name"], "newNic")

        cutover_runner = FakeRunner(az_call_bag())
        rc5 = cli.main(["cutover", "--no-check", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s",
                        "--yes", "--services", "sshd", "--park-ip", "10.0.0.55"],
                       az_factory=az_factory(cutover_runner))
        self.assertEqual(rc5, 0)
        line = "\n".join(" ".join(c) for c in cutover_runner.calls)
        self.assertIn("newNic", line)
        self.assertNotIn("nic2", line)

        final = Run(Path(run_dir), "s", "rg", "app1")
        self.assertEqual(final.get("services"), ["sshd"])
        self.assertEqual(final.get("park_ip"), "10.0.0.55")
        self.assertEqual(len(final.state["history"]), 1)
        self.assertEqual(final.state["history"][0]["services"], ["httpd"])
        self.assertEqual(final.state["history"][0]["park_ip"], "10.0.0.40")
        self.assertEqual(final.state["history"][0]["steps"]["stop-source"]["status"], "undone")


class RetireUsesPlanServiceIpTest(unittest.TestCase):
    """Finding: assess --force can overwrite facts after a cutover; retire-source must use
    the service IP recorded in the cutover plan (the ip-service-target step), not whatever
    facts say now (the source's own NIC shows the park IP again once it is on the source)."""

    def test_retire_collects_every_service_ip_of_a_multi_ip_plan(self):
        run = seed_run(tempfile.mkdtemp())
        run.put("plan", [{"name": "ip-service-target:nica/ipc1", "kind": "set-ip", "args": {"ip": "10.0.0.50"}},
                         {"name": "ip-service-target:nicb/ipc3", "kind": "set-ip", "args": {"ip": "10.0.1.50"}},
                         {"name": "health", "kind": "health", "args": {}}])
        self.assertEqual(cli._plan_service_ips(run), ["10.0.0.50", "10.0.1.50"])

    def test_retire_ignores_stale_facts_service_ip(self):
        run_dir = tempfile.mkdtemp()
        cut_over(run_dir)  # direct-ip cutover: source held 10.0.0.50, parked to 10.0.0.40
        run = Run(Path(run_dir), "s", "rg", "app1")
        stale = jsonlib.loads(jsonlib.dumps(FACTS))
        stale["nics"][0]["ipconfigs"][0]["private_ip"] = "10.0.0.40"  # assess --force refreshed facts
        run.put("facts", stale)

        vm = {"storageProfile": {"osDisk": {"managedDisk": {"id": "/x/os1"}}, "dataDisks": []},
              "networkProfile": {"networkInterfaces": [{"id": "/x/nic1"}]}}
        # the source NIC correctly holds the park IP 10.0.0.40, not the real service IP
        # 10.0.0.50: comparing against stale facts (10.0.0.40) would raise a false positive
        nic_live = {"ipConfigurations": [{"name": "ipc1", "privateIPAddress": "10.0.0.40"}]}
        runner = FakeRunner([ok("vm show", vm), ok("network nic show", nic_live), ok("application-gateway list", [])])
        rc = cli.main(["retire-source", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s"],
                      az_factory=az_factory(runner), confirm=lambda m: False)
        # reaches the deallocate confirmation (and is refused there) instead of failing on a
        # bogus "still holds the service IP" error
        self.assertEqual(rc, 1)
        self.assertEqual([c for c in runner.calls if "deallocate" in c or "delete" in c], [])


class RetireRequiresCompletedCutoverTest(unittest.TestCase):
    def _retire(self, run_dir):
        runner = FakeRunner([])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc = cli.main(["retire-source", "--vm", "rg/app1", "--run-dir", run_dir, "--subscription", "s", "--yes"],
                          az_factory=az_factory(runner))
        return rc, runner, err.getvalue()

    def test_refused_without_recorded_cutover(self):
        run_dir = tempfile.mkdtemp()
        seed_run(run_dir)
        rc, runner, err = self._retire(run_dir)
        self.assertEqual((rc, runner.calls), (1, []))
        self.assertIn("cutover", err)

    def test_refused_after_rollback_or_with_unfinished_steps(self):
        for status in ("undone", "failed", "pending"):
            run_dir = tempfile.mkdtemp()
            cut_over(run_dir)
            Run(Path(run_dir), "s", "rg", "app1").set_step("ip-park-source", status)
            rc, runner, err = self._retire(run_dir)
            self.assertEqual((rc, runner.calls), (1, []), status)
            self.assertIn("ip-park-source", err)

    def test_refused_when_health_not_done(self):
        run_dir = tempfile.mkdtemp()
        cut_over(run_dir)
        Run(Path(run_dir), "s", "rg", "app1").set_step("health", "failed")
        rc, runner, _ = self._retire(run_dir)
        self.assertEqual((rc, runner.calls), (1, []))
