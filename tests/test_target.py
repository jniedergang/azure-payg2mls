import shlex
import tempfile
import unittest
from pathlib import Path
from payg2mls.azure import Az
from payg2mls.target import create_target, manual_items, prepare_script
from tests.fakes import FakeRunner, ok

F = {"vm": {"name": "app1", "resourceGroup": "rg"}, "location": "francecentral", "size": "Standard_D2s_v5", "zone": "1",
     "security_type": "Standard", "subnet_id": "/subscriptions/s/resourceGroups/net/providers/Microsoft.Network/virtualNetworks/v/subnets/s1"}
DIFF = {"packages_added": ["httpd", "mod_ssl"], "users": ["app:1500:1501:/home/app:/bin/bash"], "groups": ["app:1500:"],
        "system_users": ["apache"], "units": ["httpd.service"], "fstab": ["UUID=c /data xfs defaults 0 2"],
        "firewall": ["public http", "public 8443/tcp"], "cron": [{"user": "app", "lines": ["*/5 * * * * date"]}],
        "sysctl": ["vm.swappiness = 10"], "etc_files": ["/etc/httpd/conf/httpd.conf"], "ports": ["tcp 80"],
        "image_packages": 3}


class PrepareTest(unittest.TestCase):
    def test_script_contents(self):
        s = prepare_script(DIFF)
        self.assertIn("dnf -y install httpd mod_ssl", s)
        self.assertIn("groupadd -g 1500 app", s)
        self.assertIn("useradd -u 1500 -g 1501 -d /home/app -s /bin/bash -m app", s)
        self.assertIn("UUID=c /data xfs defaults,nofail 0 2", s)
        self.assertIn("firewall-cmd --permanent --zone=public --add-service=http", s)
        self.assertIn("firewall-cmd --permanent --zone=public --add-port=8443/tcp", s)
        self.assertIn("crontab -u app", s)
        self.assertIn("/etc/sysctl.d/90-payg2mls.conf", s)
        self.assertIn("systemctl enable httpd.service", s)

    def test_manual_items(self):
        m = manual_items(DIFF)
        self.assertTrue(any("/etc/httpd/conf/httpd.conf" in x for x in m))
        self.assertTrue(any("apache" in x for x in m))

    def test_useradd_old_four_field_format_omits_gid(self):
        # Backward compatibility with inventories collected before the gid field was added.
        d = dict(DIFF, users=["app:1500:/home/app:/bin/bash"])
        s = prepare_script(d)
        self.assertIn("useradd -u 1500 -d /home/app -s /bin/bash -m app", s)

    def test_malformed_fstab_line_is_skipped_not_crashing(self):
        d = dict(DIFF, fstab=["/data"])  # too few fields to replay safely
        s = prepare_script(d)  # must not raise IndexError
        self.assertNotIn("/data", s)
        m = manual_items(d)
        self.assertTrue(any("/data" in x for x in m))

    def test_cron_and_sysctl_guards_are_idempotent_markers(self):
        s = prepare_script(DIFF)
        self.assertIn("grep -qxF -e '*/5 * * * * date'", s)
        self.assertIn("grep -qxF -e 'vm.swappiness = 10'", s)

    def test_prepare_script_is_valid_bash(self):
        import shutil
        import subprocess
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        s = prepare_script(DIFF)
        r = subprocess.run(["bash", "-n"], input=s, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_sysctl_guard_does_not_duplicate_on_rerun(self):
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        s = prepare_script(DIFF)
        guard = "\n".join(l for l in s.splitlines() if "grep -qxF" in l and "sysctl.d/90-payg2mls.conf" in l)
        self.assertTrue(guard)
        tmp = Path(tempfile.mkdtemp())
        conf = tmp / "90-payg2mls.conf"
        script = guard.replace("/etc/sysctl.d/90-payg2mls.conf", str(conf))
        subprocess.run(["bash", "-c", script], check=True)
        subprocess.run(["bash", "-c", script], check=True)
        lines = conf.read_text().splitlines()
        self.assertEqual(lines.count("vm.swappiness = 10"), 1)

    def test_lines_starting_with_a_dash_are_written_verbatim(self):
        # sysctl.d accepts '-key = value' (ignore errors); echo would take '-e'/'-n' as options
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        s = prepare_script(dict(DIFF, sysctl=["-e = 1"]))
        self.assertNotIn("echo", "\n".join(l for l in s.splitlines() if "sysctl.d" in l or "crontab" in l))
        guard = "\n".join(l for l in s.splitlines() if "grep -qxF" in l and "sysctl.d/90-payg2mls.conf" in l)
        conf = Path(tempfile.mkdtemp()) / "90.conf"
        for _ in range(2):  # the guard must also recognise the line on a rerun
            subprocess.run(["bash", "-c", guard.replace("/etc/sysctl.d/90-payg2mls.conf", str(conf))], check=True)
        self.assertEqual(conf.read_text(), "-e = 1\n")

    def test_cron_guard_does_not_duplicate_on_rerun(self):
        import os
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        s = prepare_script(DIFF)
        cron_lines = "\n".join(l for l in s.splitlines() if "crontab -u" in l)
        self.assertTrue(cron_lines)
        tmp = Path(tempfile.mkdtemp())
        store = tmp / "crontab-app"
        bindir = tmp / "bin"
        bindir.mkdir()
        fake_crontab = bindir / "crontab"
        fake_crontab.write_text(
            "#!/bin/bash\n"
            "store=%s\n"
            "if [ \"$3\" = '-l' ]; then cat \"$store\" 2>/dev/null; exit 0; fi\n"
            "if [ \"$3\" = '-' ]; then cat > \"$store\"; exit 0; fi\n"
            "exit 1\n" % shlex.quote(str(store))
        )
        fake_crontab.chmod(0o755)
        env = dict(os.environ, PATH="%s:%s" % (bindir, os.environ.get("PATH", "")))
        subprocess.run(["bash", "-c", cron_lines], check=True, env=env)
        subprocess.run(["bash", "-c", cron_lines], check=True, env=env)
        content = store.read_text().splitlines() if store.exists() else []
        self.assertEqual(content.count("*/5 * * * * date"), 1)


NET = {"nics": [{"nsg_id": "/x/networkSecurityGroups/app-nsg", "accelerated_networking": True,
                 "ipconfigs": [{"asgs": ["/x/applicationSecurityGroups/web", "/x/applicationSecurityGroups/app"]}]}]}


class CreateNetworkTest(unittest.TestCase):
    def _create(self, f):
        az = Az(runner=FakeRunner([]), dry_run=True, echo=lambda m: None)
        key = Path(tempfile.mkdtemp()) / "k.pub"
        key.write_text("ssh-ed25519 AAAA test")
        create_target(az, None, f, "urn", "app1-mls", "10.0.0.41", key, None)
        return az.planned[0]

    def test_create_copies_source_nsg_asgs_and_accelerated_networking(self):
        c = self._create(dict(F, **NET))
        self.assertEqual(c[c.index("--nsg") + 1], "/x/networkSecurityGroups/app-nsg")
        i = c.index("--asgs")
        self.assertEqual(c[i + 1:i + 3], ["/x/applicationSecurityGroups/web", "/x/applicationSecurityGroups/app"])
        self.assertEqual(c[c.index("--accelerated-networking") + 1], "true")

    def test_create_without_source_nsg_creates_none(self):
        c = self._create(F)  # facts recorded before the NSG was collected
        self.assertEqual(c[c.index("--nsg") + 1], "")
        self.assertNotIn("--asgs", c)


class CreateTest(unittest.TestCase):
    def test_create_on_parking_ip_and_register(self):
        nic = {"id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/app1-mlsVMNic",
               "name": "app1-mlsVMNic", "ipConfigurations": [{"name": "ipconfigapp1-mls", "privateIPAddress": "10.0.0.41"}]}
        r = FakeRunner([ok("vm create", {}), ok("vm show", {"networkProfile": {"networkInterfaces": [{"id": nic["id"]}]}}),
                        ok("network nic show", nic)])
        scripts = []

        class G:
            def run(self, vm, script):
                scripts.append(script)
                return ""
        key = Path(tempfile.mkdtemp()) / "k.pub"
        key.write_text("ssh-ed25519 AAAA test")
        reg = key.with_name("register.sh")
        reg.write_text("echo register")
        t = create_target(Az(runner=r), G(), F, "susellc:suse-mls-9-byos:gen2:2026.11.10", "app1-mls", "10.0.0.41", key, reg)
        create = r.calls[0]
        self.assertIn("--private-ip-address", create)
        self.assertIn("10.0.0.41", create)
        self.assertIn("--zone", create)
        self.assertIn("--public-ip-address", create)
        self.assertEqual(create[create.index("--public-ip-address") + 1], "")
        self.assertEqual(t["ipconfig"], "ipconfigapp1-mls")
        self.assertIn("echo register", scripts[0])

    def test_dry_run_skips_read_back_and_register(self):
        # dry-run never actually creates the VM (az.write is a no-op): reading it back
        # or running the register script against it would be a real call against nothing.
        r = FakeRunner([])
        scripts = []

        class G:
            def run(self, vm, script):
                scripts.append(script)
                return ""
        key = Path(tempfile.mkdtemp()) / "k.pub"
        key.write_text("ssh-ed25519 AAAA test")
        reg = key.with_name("register.sh")
        reg.write_text("echo register")
        echoed = []
        az = Az(runner=r, dry_run=True, echo=lambda line: echoed.append(line))
        t = create_target(az, G(), F, "susellc:suse-mls-9-byos:gen2:2026.11.10", "app1-mls", "10.0.0.41", key, reg)
        self.assertIsNone(t)
        self.assertEqual(r.calls, [])
        self.assertEqual(scripts, [])
        self.assertTrue(any("vm create" in e for e in echoed))


if __name__ == "__main__":
    unittest.main()


class AdoptTargetTest(unittest.TestCase):
    NIC = {"id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/mls1VMNic",
           "name": "mls1VMNic", "ipConfigurations": [{"name": "ipconfigmls1", "privateIPAddress": "10.0.0.41",
                                                     "subnet": {"id": "/x/subnets/s1"}}]}

    def _vm(self, publisher):
        return {"storageProfile": {"imageReference": {"publisher": publisher}},
                "networkProfile": {"networkInterfaces": [{"id": self.NIC["id"]}]}}

    def test_adopt_existing_vm_writes_nothing(self):
        from payg2mls.target import adopt_target
        r = FakeRunner([ok("vm show", self._vm("susellc")), ok("network nic show", self.NIC)])
        t = adopt_target(Az(runner=r), None, "rg", "mls1", "/x/subnets/s1", None)
        self.assertEqual(t, {"name": "mls1", "nic_id": self.NIC["id"], "nic_name": "mls1VMNic", "nic_rg": "rg",
                             "ipconfig": "ipconfigmls1", "private_ip": "10.0.0.41"})
        self.assertFalse(any("create" in c for c in r.calls))

    def test_adopt_warns_when_nsg_or_asgs_differ(self):
        from payg2mls.target import adopt_target
        n = dict(self.NIC, networkSecurityGroup={"id": "/x/networkSecurityGroups/other"})
        r = FakeRunner([ok("vm show", self._vm("susellc")), ok("network nic show", n)])
        t = adopt_target(Az(runner=r), None, "rg", "mls1", "/x/subnets/s1", None, source=dict(F, **NET))
        self.assertTrue(any("NSG" in w for w in t["warnings"]))
        self.assertTrue(any("application security groups" in w for w in t["warnings"]))

    def test_adopt_no_warning_when_network_matches(self):
        from payg2mls.target import adopt_target
        n = dict(self.NIC, networkSecurityGroup={"id": "/X/networkSecurityGroups/APP-NSG"})
        n["ipConfigurations"] = [dict(n["ipConfigurations"][0], applicationSecurityGroups=[
            {"id": "/x/applicationSecurityGroups/app"}, {"id": "/x/applicationSecurityGroups/web"}])]
        r = FakeRunner([ok("vm show", self._vm("susellc")), ok("network nic show", n)])
        t = adopt_target(Az(runner=r), None, "rg", "mls1", "/x/subnets/s1", None, source=dict(F, **NET))
        self.assertNotIn("warnings", t)

    def test_adopt_refuses_red_hat_image(self):
        from payg2mls.target import adopt_target
        r = FakeRunner([ok("vm show", self._vm("RedHat")), ok("network nic show", self.NIC)])
        with self.assertRaises(RuntimeError):
            adopt_target(Az(runner=r), None, "rg", "mls1", "/x/subnets/s1", None)

    def test_adopt_refuses_other_subnet(self):
        from payg2mls.target import adopt_target
        r = FakeRunner([ok("vm show", self._vm("susellc")), ok("network nic show", self.NIC)])
        with self.assertRaises(RuntimeError):
            adopt_target(Az(runner=r), None, "rg", "mls1", "/x/subnets/other", None)


NICID = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/"
MULTI = dict(F, nics=[
    {"id": "/x/nicb", "name": "nicb", "rg": "rg", "primary": False, "nsg_id": "/x/nsgB", "accelerated_networking": False,
     "ipconfigs": [{"name": "ipc3", "primary": True, "private_ip": "10.0.1.50", "subnet_id": "/x/snetB", "asgs": ["/x/asgB"]}]},
    {"id": "/x/nica", "name": "nica", "rg": "rg", "primary": True, "nsg_id": "/x/nsgA", "accelerated_networking": True,
     "ipconfigs": [{"name": "ipc2", "primary": False, "private_ip": "10.0.0.51", "subnet_id": "/x/snetA", "asgs": []},
                   {"name": "ipc1", "primary": True, "private_ip": "10.0.0.50", "subnet_id": "/x/snetA", "asgs": []}]}])


def _tnics(extra=True):
    a = {"id": NICID + "app1-mlsVMNic", "name": "app1-mlsVMNic", "ipConfigurations": [
        {"name": "ipconfigapp1-mls", "primary": True, "privateIPAddress": "10.0.0.41", "subnet": {"id": "/x/snetA"}},
        {"name": "ipc2", "primary": False, "privateIPAddress": "10.0.0.42", "subnet": {"id": "/x/snetA"}}]}
    b = {"id": NICID + "app1-mls-nic01", "name": "app1-mls-nic01", "networkSecurityGroup": {"id": "/x/nsgB"}, "ipConfigurations": [
        {"name": "ipconfig1", "primary": True, "privateIPAddress": "10.0.1.42", "subnet": {"id": "/x/snetB"},
         "applicationSecurityGroups": [{"id": "/x/asgB"}]}]}
    vm = {"storageProfile": {"imageReference": {"publisher": "susellc"}},
          "networkProfile": {"networkInterfaces": [{"id": a["id"], "primary": True}, {"id": b["id"], "primary": False}]}}
    return vm, a, b


class MultiNicTargetTest(unittest.TestCase):
    def key(self):
        k = Path(tempfile.mkdtemp()) / "k.pub"
        k.write_text("ssh-ed25519 AAAA test")
        return k

    def test_create_replicates_the_source_layout(self):
        vm, a, b = _tnics()
        one = {"networkProfile": {"networkInterfaces": [{"id": a["id"]}]}}
        a1 = dict(a, ipConfigurations=a["ipConfigurations"][:1])
        r = FakeRunner([ok("vm create", {}), ok("vm show", one), ok("network nic show", a1),
                        ok("ip-config create", {}), ok("network nic create", {}), ok("vm deallocate", {}),
                        ok("vm nic add", {}), ok("vm start", {}),
                        ok("vm show", vm), ok("network nic show --ids " + a["id"], a), ok("network nic show --ids " + b["id"], b)])
        t = create_target(Az(runner=r), None, MULTI, "urn", "app1-mls", "10.0.0.40", self.key(), None)
        create = r.calls[0]
        self.assertEqual(create[create.index("--subnet") + 1], "/x/snetA")
        self.assertEqual(create[create.index("--nsg") + 1], "/x/nsgA")
        line = lambda needle: next(c for c in r.calls if needle in " ".join(c))
        ipc = line("ip-config create")
        self.assertEqual((ipc[ipc.index("--nic-name") + 1], ipc[ipc.index("-n") + 1], ipc[ipc.index("--subnet") + 1]),
                         ("app1-mlsVMNic", "ipc2", "/x/snetA"))
        nic = line("network nic create")
        self.assertEqual(nic[nic.index("-n") + 1], "app1-mls-nic01")
        self.assertEqual(nic[nic.index("--network-security-group") + 1], "/x/nsgB")
        self.assertEqual(nic[nic.index("--accelerated-networking") + 1], "false")
        self.assertEqual(nic[nic.index("--asgs") + 1], "/x/asgB")
        add = line("vm nic add")
        self.assertEqual(add[add.index("--nics") + 1], "app1-mls-nic01")
        self.assertEqual(add[add.index("--primary-nic") + 1], a["id"])
        self.assertEqual([p["private_ip"] for p in t["pairs"]], ["10.0.0.41", "10.0.0.42", "10.0.1.42"])
        self.assertEqual([(p["src_nic"], p["src_ipconfig"]) for p in t["pairs"]], [("nica", "ipc1"), ("nica", "ipc2"), ("nicb", "ipc3")])
        self.assertEqual(t["pairs"][2]["nic"], "app1-mls-nic01")

    def test_dry_run_prints_the_whole_layout(self):
        echoed = []
        az = Az(runner=FakeRunner([]), dry_run=True, echo=echoed.append)
        self.assertIsNone(create_target(az, None, MULTI, "urn", "app1-mls", "10.0.0.40", self.key(), None))
        text = "\n".join(echoed)
        for needle in ("vm create", "ip-config create", "app1-mlsVMNic", "network nic create", "vm deallocate", "vm nic add", "vm start"):
            self.assertIn(needle, text)

    def test_adopt_pairs_in_canonical_order_and_checks_each_subnet(self):
        from payg2mls.target import adopt_target
        vm, a, b = _tnics()
        r = FakeRunner([ok("vm show", vm), ok("network nic show --ids " + a["id"], a), ok("network nic show --ids " + b["id"], b)])
        t = adopt_target(Az(runner=r), None, "rg", "app1-mls", "/x/snetA", None, source=MULTI)
        self.assertEqual([(p["src_ipconfig"], p["ipconfig"]) for p in t["pairs"]], [("ipc1", "ipconfigapp1-mls"), ("ipc2", "ipc2"), ("ipc3", "ipconfig1")])
        self.assertTrue(any("nica" in w and "NSG" in w for w in t["warnings"]))  # the source primary NIC has nsgA, the target none
        b2 = dict(b, ipConfigurations=[dict(b["ipConfigurations"][0], subnet={"id": "/x/other"})])
        r = FakeRunner([ok("vm show", vm), ok("network nic show --ids " + a["id"], a), ok("network nic show --ids " + b["id"], b2)])
        with self.assertRaises(RuntimeError):
            adopt_target(Az(runner=r), None, "rg", "app1-mls", "/x/snetA", None, source=MULTI)

    def test_adopt_refuses_a_different_layout(self):
        from payg2mls.target import adopt_target
        vm, a, b = _tnics()
        vm1 = dict(vm, networkProfile={"networkInterfaces": [{"id": a["id"]}]})
        r = FakeRunner([ok("vm show", vm1), ok("network nic show", a)])
        with self.assertRaisesRegex(RuntimeError, "IP configuration"):
            adopt_target(Az(runner=r), None, "rg", "app1-mls", "/x/snetA", None, source=MULTI)
