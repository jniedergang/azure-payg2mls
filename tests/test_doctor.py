import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from payg2mls import cli, doctor
from payg2mls.azure import Az
from tests.fakes import FakeRunner, fail, ok

SUB = "00000000-0000-0000-0000-000000000001"
NET = "/subscriptions/%s/resourceGroups/net-rg/providers/Microsoft.Network/" % SUB
ALL = [{"actions": ["*"], "notActions": []}]


def rc_ok(text):
    return {"value": [{"code": "ProvisioningState/succeeded", "message": "Enable succeeded: \n[stdout]\n%s\n[stderr]\n\n" % text}]}


def happy(perms=None, terms=True, version="2.80.0", subs=1, net_perms=None):
    r = [ok("az version", {"azure-cli": version}),
         ok("account show", {"id": SUB, "user": {"name": "ops@example.com"}}),
         ok("account list", [{"id": SUB, "name": "main", "isDefault": True}] +
            [{"id": "sub-%d" % i, "name": "other%d" % i, "isDefault": False} for i in range(1, subs)])]
    r += [ok("provider show -n %s " % ns, "Registered") for ns in doctor.PROVIDERS]
    r += [ok("resourceGroups/app-rg/providers/Microsoft.Authorization", {"value": perms if perms is not None else ALL})]
    r += [ok("resourceGroups/net-rg/providers/Microsoft.Authorization", {"value": net_perms if net_perms is not None else ALL})]
    r += [ok("terms show --urn " + doctor.TERMS_URN % m, {"accepted": terms}) for m in doctor.MLS_MAJORS]
    return r


VM_CALLS = [
    ok("vm show -g app-rg -n app01", {"networkProfile": {"networkInterfaces": [{"id": "/subscriptions/x/nic1"}]}}),
    ok("nic show --ids /subscriptions/x/nic1", {"networkSecurityGroup": {"id": NET + "networkSecurityGroups/nsg"},
                                                "ipConfigurations": [{"subnet": {"id": NET + "virtualNetworks/v/subnets/s"},
                                                                      "loadBalancerBackendAddressPools": [{"id": NET + "loadBalancers/lb/backendAddressPools/web"}]}]}),
    ok("get-instance-view", "PowerState/running"),
    ok("run-command invoke", rc_ok("payg2mls-doctor-ok")),
    ok("run-command invoke", rc_ok("version 9.6\nrepo susemanager:sll-9-updates-x86_64 ok suma.example\nreg suma-channels yes")),
]


def make(responses, rg="app-rg", vm=None, interactive=False, answers=(), login=None):
    runner = FakeRunner(responses)
    az = Az(runner=runner, echo=lambda *a: None)
    answers = list(answers)
    lines = []
    d = doctor.Doctor(az, rg, vm, interactive=interactive, ask=lambda q: answers.pop(0), login=login,
                      out=lines.append, python=(3, 11))
    return d, runner, lines


def by_key(checks):
    return {c.key: c for c in checks}


class DoctorTest(unittest.TestCase):
    def test_everything_in_place(self):
        d, runner, _ = make(happy())
        c = by_key(d.run())
        self.assertEqual({k: v.status for k, v in c.items()},
                         {"python": "ok", "az": "ok", "login": "ok", "subscription": "ok", "providers": "ok",
                          "rights": "ok", "terms": "ok"})
        self.assertTrue(all(o for o, _ in doctor.commands(d.checks).values()))
        self.assertFalse(any("terms accept" in " ".join(x) for x in runner.calls))

    def test_az_missing_stops_early(self):
        def runner(args):
            raise FileNotFoundError("az")
        d = doctor.Doctor(Az(runner=runner, echo=lambda *a: None), out=lambda l: None, python=(3, 11))
        c = by_key(d.run())
        self.assertEqual(c["az"].status, "fail")
        self.assertIn("install", c["az"].fix.lower())
        self.assertEqual(c["rights"].status, "skip")
        self.assertFalse(any(o for o, _ in doctor.commands(d.checks).values()))

    def test_old_python_fails(self):
        d, _, _ = make(happy())
        d.python = (3, 8)
        self.assertEqual(by_key(d.run())["python"].status, "fail")

    def test_az_291_warns(self):
        d, _, _ = make(happy(version="2.91.0"))
        c = by_key(d.run())["az"]
        self.assertEqual(c.status, "warn")
        self.assertIn("az rest", c.fix)

    def test_not_logged_in_non_interactive(self):
        r = [ok("az version", {"azure-cli": "2.80.0"}), fail("account show", "AuthenticationError", "Please run 'az login'")]
        d, _, _ = make(r)
        c = by_key(d.run())
        self.assertEqual(c["login"].status, "fail")
        self.assertIn("az login", c["login"].fix)
        self.assertEqual(c["providers"].status, "skip")

    def test_not_logged_in_interactive_runs_login(self):
        called = []
        r = [fail("account show", "AuthenticationError", "Please run 'az login'")] + happy()
        d, _, _ = make(r, interactive=True, answers=["y"], login=lambda: called.append(1) or 0)
        c = by_key(d.run())
        self.assertEqual(called, [1])
        self.assertEqual(c["login"].status, "ok")

    def test_pick_another_subscription(self):
        r = happy(subs=3) + [ok("account set --subscription sub-2", None)]
        d, runner, _ = make(r, interactive=True, answers=["3"])
        c = by_key(d.run())
        self.assertIn("sub-2", c["subscription"].detail)
        self.assertTrue(any("account set" in " ".join(x) for x in runner.calls))

    def test_unregistered_provider_registered_on_confirmation(self):
        r = [ok("provider show -n Microsoft.CostManagement ", "NotRegistered")] + happy() + \
            [ok("provider register -n Microsoft.CostManagement", None)]
        d, runner, _ = make(r, interactive=True, answers=["y"])
        c = by_key(d.run())["providers"]
        self.assertEqual(c.status, "warn")
        self.assertTrue(any("provider register" in " ".join(x) for x in runner.calls))

    def test_unregistered_provider_non_interactive_only_reports(self):
        r = [ok("provider show -n Microsoft.CostManagement ", "NotRegistered")] + happy()
        d, runner, _ = make(r)
        c = by_key(d.run())["providers"]
        self.assertEqual(c.status, "fail")
        self.assertEqual(c.blocks, ["billing"])
        self.assertIn("az provider register -n Microsoft.CostManagement", c.fix)
        self.assertFalse(any("provider register" in " ".join(x) for x in runner.calls))

    def test_missing_rights_name_the_commands(self):
        perms = [{"actions": ["Microsoft.Compute/*/read", "Microsoft.Network/networkInterfaces/read",
                              "Microsoft.Compute/virtualMachines/runCommand/action", "Microsoft.Storage/*"],
                  "notActions": ["Microsoft.Storage/storageAccounts/write"]}]
        d, _, _ = make(happy(perms=perms))
        c = by_key(d.run())["rights"]
        self.assertEqual(c.status, "fail")
        usable = doctor.commands(d.checks)
        self.assertFalse(usable["assess"][0])  # notActions removes storage account creation
        self.assertTrue(usable["prepare"][0])
        self.assertTrue(usable["create-target --adopt"][0])
        self.assertFalse(usable["cutover"][0])
        self.assertIn("Contributor", c.fix)

    def test_terms_not_accepted_warns_and_never_accepts(self):
        d, runner, _ = make(happy(terms=False))
        c = by_key(d.run())["terms"]
        self.assertEqual(c.status, "warn")
        self.assertIn("az vm image terms accept --urn susellc:suse-mls-9-byos:gen2:latest", c.fix)
        self.assertIn("--adopt", c.fix)
        usable = doctor.commands(d.checks)
        self.assertFalse(usable["create-target"][0])
        self.assertTrue(usable["create-target --adopt"][0])
        self.assertFalse(any("terms accept" in " ".join(x) for x in runner.calls))

    def test_unreadable_terms_block_catalogue_creation(self):
        r = [fail("terms show --urn " + doctor.TERMS_URN % m, "AuthorizationFailed", "no access") for m in doctor.MLS_MAJORS] + happy()
        d, _, _ = make(r)
        c = by_key(d.run())["terms"]
        self.assertEqual(c.status, "warn")
        self.assertFalse(doctor.commands(d.checks)["create-target"][0])

    def test_vm_checks_network_resource_groups_and_guest(self):
        net = [{"actions": ["Microsoft.Network/*/read"], "notActions": []}]
        d, runner, _ = make(happy(net_perms=net) + VM_CALLS, vm="app01")
        c = by_key(d.run())
        self.assertEqual(c["guest"].status, "ok")
        self.assertEqual(c["repos"].status, "ok")
        self.assertIn("1 repositories answer", c["repos"].detail)
        self.assertEqual(c["rights"].status, "fail")
        self.assertIn("loadBalancers/backendAddressPools/join/action on net-rg", c["rights"].fix)
        usable = doctor.commands(d.checks)
        self.assertFalse(usable["cutover"][0])
        self.assertFalse(usable["create-target"][0])  # subnet and NSG join
        self.assertTrue(usable["assess"][0])

    def test_stopped_vm(self):
        calls = VM_CALLS[:2] + [ok("get-instance-view", "PowerState/deallocated")]
        d, _, _ = make(happy() + calls, vm="app01")
        c = by_key(d.run())["guest"]
        self.assertEqual(c.status, "fail")
        self.assertIn("az vm start", c.fix)


class DoctorReposTest(unittest.TestCase):
    def test_unregistered_guest_warns_with_the_fix(self):
        calls = VM_CALLS[:-1] + [ok("run-command invoke", rc_ok("version 9.6\nrepo rhel-9-baseos ok rhui.example"))]
        d, _, _ = make(happy() + calls, vm="app01")
        c = by_key(d.run())["repos"]
        self.assertEqual(c.status, "warn")
        self.assertIn("not registered", c.fix)
        self.assertIn("Register the system", c.fix)


class DoctorCliTest(unittest.TestCase):
    def test_cli_report_and_exit_code(self):
        d = tempfile.mkdtemp()
        runner = FakeRunner(happy(terms=False))
        factory = lambda a: Az(runner=runner, subscription=a.subscription, echo=lambda *x: None)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["doctor", "--rg", "app-rg", "--run-dir", d, "--non-interactive", "--json"], az_factory=factory)
        self.assertEqual(rc, 0)  # warnings only
        data = json.loads(out.getvalue())
        self.assertFalse(data["commands"]["create-target"])
        self.assertIn("Environment check", Path(d, "doctor.html").read_text(encoding="utf-8"))
        self.assertIn("WARN", err.getvalue())

    def test_cli_fails_when_not_logged_in(self):
        d = tempfile.mkdtemp()
        runner = FakeRunner([ok("az version", {"azure-cli": "2.80.0"}), fail("account show", "AuthenticationError", "x")])
        factory = lambda a: Az(runner=runner, subscription=a.subscription, echo=lambda *x: None)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main(["doctor", "--run-dir", d, "--non-interactive"], az_factory=factory)
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
