import unittest
from payg2mls.azure import Az
from payg2mls.steps import Executor
from tests.fakes import FakeRunner, ok

LB = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/loadBalancers/lb1"
POOL = LB + "/backendAddressPools/be"
RULE = LB + "/inboundNatRules/ssh"
AGW_POOL = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/applicationGateways/agw/backendAddressPools/web"
PIP = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/publicIPAddresses/pip1"
NICA = {"nic_rg": "rg", "nic": "n", "ipconfig": "c"}


def nic(ip="10.0.0.9", alloc="Dynamic", **fields):
    return {"ipConfigurations": [dict({"name": "c", "privateIPAddress": ip, "privateIPAllocationMethod": alloc}, **fields)]}


def vm(*disk_ids):
    return {"storageProfile": {"dataDisks": [{"name": d.rsplit("/", 1)[-1], "managedDisk": {"id": d}} for d in disk_ids]}}


class FakeGuest:
    def __init__(self):
        self.scripts = []

    def run(self, vm, script):
        self.scripts.append((vm, script))
        return ""


class ExecutorTest(unittest.TestCase):
    def ex(self, responses):
        self.r = FakeRunner(responses)
        self.g = FakeGuest()
        return Executor(Az(runner=self.r), self.g, "rg", health_check=lambda vm: True)

    def writes(self):
        return [c for c in self.r.calls if "show" not in c]

    def test_set_ip_static(self):
        self.ex([ok("nic show", nic()), ok("ip-config update", {})]).do("set-ip", dict(NICA, vm="v", ip="10.0.0.40"))
        c = self.r.calls[1]
        self.assertIn("10.0.0.40", c)
        self.assertIn("Static", " ".join(c))

    def test_vm_power_steps_skip_when_already_in_state(self):
        x = self.ex([ok("vm show", {"powerState": "VM running"}), ok("vm deallocate", {}),
                     ok("vm show", {"powerState": "VM deallocated"}),
                     ok("vm show", {"powerState": "VM deallocated"}), ok("vm start", {}),
                     ok("vm show", {"powerState": "VM running"})])
        x.do("vm-deallocate", {"vm": "app1"})
        x.do("vm-deallocate", {"vm": "app1"})
        x.do("vm-start", {"vm": "app1"})
        x.do("vm-start", {"vm": "app1"})
        self.assertEqual([w for c in self.r.calls for w in ("deallocate", "start") if w in c], ["deallocate", "start"])

    def test_set_ip_skips_when_already_set(self):
        self.ex([ok("nic show", nic("10.0.0.40", "Static"))]).do("set-ip", dict(NICA, vm="v", ip="10.0.0.40"))
        self.assertEqual(self.writes(), [])

    def test_attach_detach(self):
        e = self.ex([ok("vm show", vm()), ok("vm disk attach", {}), ok("vm show", vm("/x/d1")), ok("vm disk detach", {})])
        e.do("attach-disk", {"vm": "t", "disk_id": "/x/d1", "lun": 0, "caching": "ReadOnly"})
        e.do("detach-disk", {"vm": "s", "disk": "d1"})
        attach = self.writes()[0]
        self.assertIn("--lun", attach)
        self.assertIn("ReadOnly", attach)
        self.assertIn("detach", self.writes()[1])

    def test_attach_detach_skip_when_already_done(self):
        e = self.ex([ok("vm show", vm("/X/D1")), ok("vm show", vm())])
        e.do("attach-disk", {"vm": "t", "disk_id": "/x/d1", "lun": 0, "caching": "ReadOnly"})
        e.do("detach-disk", {"vm": "s", "disk": "d1"})
        self.assertEqual(self.writes(), [])

    def test_move_public_ip(self):
        src, dst = dict(NICA, nic="src"), dict(NICA, nic="dst")
        e = self.ex([ok("nic show -g rg -n src", nic(publicIPAddress={"id": PIP})), ok("nic show -g rg -n dst", nic()),
                     ok("ip-config update", {}), ok("ip-config update", {})])
        e.do("move-public-ip", {"pip_id": PIP, "src": src, "dst": dst})
        rm, add = self.writes()
        self.assertIn("src", rm)
        self.assertIn("publicIPAddress", rm)
        self.assertIn("dst", add)
        self.assertIn(PIP, add)

    def test_move_public_ip_half_done_only_attaches(self):
        # interrupted between the two writes: the public IP is on neither NIC
        src, dst = dict(NICA, nic="src"), dict(NICA, nic="dst")
        e = self.ex([ok("nic show -g rg -n src", nic()), ok("nic show -g rg -n dst", nic()), ok("ip-config update", {})])
        e.do("move-public-ip", {"pip_id": PIP, "src": src, "dst": dst})
        self.assertEqual(len(self.writes()), 1)
        self.assertIn("dst", self.writes()[0])
        self.assertIn(PIP, self.writes()[0])

    def test_move_public_ip_skips_when_done(self):
        src, dst = dict(NICA, nic="src"), dict(NICA, nic="dst")
        e = self.ex([ok("nic show -g rg -n src", nic()), ok("nic show -g rg -n dst", nic(publicIPAddress={"id": PIP.upper()}))])
        e.do("move-public-ip", {"pip_id": PIP, "src": src, "dst": dst})
        self.assertEqual(self.writes(), [])

    def test_pool_and_nat_skip_when_in_wanted_state(self):
        e = self.ex([ok("nic show", nic(loadBalancerBackendAddressPools=[{"id": POOL}])), ok("nic show", nic()),
                     ok("nic show", nic(loadBalancerInboundNatRules=[{"id": RULE}])), ok("nic show", nic()),
                     ok("nic show", nic(applicationGatewayBackendAddressPools=[{"id": AGW_POOL}])), ok("nic show", nic())])
        e.do("pool-add", dict(NICA, pool_id=POOL))
        e.do("pool-remove", dict(NICA, pool_id=POOL))
        e.do("nat-add", dict(NICA, rule_id=RULE))
        e.do("nat-remove", dict(NICA, rule_id=RULE))
        e.do("appgw-pool-add", dict(NICA, pool_id=AGW_POOL))
        e.do("appgw-pool-remove", dict(NICA, pool_id=AGW_POOL))
        self.assertEqual(self.writes(), [])

    def test_nat_add_and_remove(self):
        e = self.ex([ok("nic show", nic()), ok("inbound-nat-rule add", {}),
                     ok("nic show", nic(loadBalancerInboundNatRules=[{"id": RULE}])), ok("inbound-nat-rule remove", {})])
        e.do("nat-add", dict(NICA, rule_id=RULE))
        e.do("nat-remove", dict(NICA, rule_id=RULE))
        add, rm = self.writes()
        self.assertEqual(add[add.index("--lb-name") + 1], "lb1")
        self.assertEqual(add[add.index("--inbound-nat-rule") + 1], "ssh")
        self.assertIn("remove", rm)

    def test_health(self):
        e = Executor(Az(runner=FakeRunner([])), FakeGuest(), "rg", health_check=lambda vm: False)
        with self.assertRaises(RuntimeError):
            e.do("health", {"vm": "t"})

    def test_dry_run_reads_nothing_skips_health_and_plans_writes(self):
        # earlier steps did not run in a dry run, so the current state says nothing
        az = Az(runner=FakeRunner([]), dry_run=True, echo=lambda m: None)
        e = Executor(az, FakeGuest(), "rg", health_check=lambda vm: False)
        e.do("detach-disk", {"vm": "s", "disk": "d1"})
        e.do("set-ip", dict(NICA, vm="v", ip="10.0.0.40"))
        e.do("pool-add", dict(NICA, pool_id=POOL))
        e.do("move-public-ip", {"pip_id": PIP, "src": NICA, "dst": NICA})
        e.do("health", {"vm": "t"})
        self.assertEqual(len(az.planned), 5)

    def test_guest_steps(self):
        e = self.ex([])
        e.do("stop-services", {"vm": "s", "services": ["httpd", "app"]})
        e.do("unmount", {"vm": "s", "luns": [0, 2]})
        self.assertIn("systemctl stop httpd app", self.g.scripts[0][1])
        self.assertIn("umount", self.g.scripts[1][1])

    def test_unmount_and_mount_touch_only_the_moved_data_disks(self):
        # RHEL Azure images put /var, /usr, /home and /tmp on LVM in the OS disk: the
        # cutover must never try to unmount them (bench, 2026-12-03: "umount: /var: target is busy")
        e = self.ex([])
        e.do("unmount", {"vm": "s", "luns": [0, 2]})
        e.do("mount", {"vm": "t", "luns": [0, 2]})
        # the unmount never walks fstab; the mount reads it only to check the entries
        # backed by the moved LUNs
        self.assertNotIn("/etc/fstab", self.g.scripts[0][1])
        self.assertIn("grep -qxF \"$dev\"", self.g.scripts[1][1])
        for _, script in self.g.scripts:
            self.assertIn("for L in 0 2", script)
            self.assertIn("/dev/disk/azure/scsi1/lun$L", script)

    def test_combined_steps_use_one_guest_call_each(self):
        # bench 2026-12-03: each run-command costs about 30 s, so stop+unmount and
        # mount+start each go in a single call
        e = self.ex([])
        e.do("stop-unmount", {"vm": "s", "services": ["httpd"], "luns": [0]})
        e.do("mount-start", {"vm": "t", "services": ["httpd"], "luns": [0]})
        self.assertEqual(len(self.g.scripts), 2)
        stop, start = self.g.scripts[0][1], self.g.scripts[1][1]
        self.assertLess(stop.index("systemctl stop httpd"), stop.index("umount"))
        self.assertLess(start.index("mount -a"), start.index("systemctl restart httpd"))

    def test_appgw_ip_add_and_remove(self):
        gw = {"backendAddressPools": [{"name": "web", "backendAddresses": [{"ipAddress": "10.0.0.50"}]}]}
        agw = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/applicationGateways/agw"
        gw2 = {"backendAddressPools": [{"name": "web", "backendAddresses": [{"ipAddress": "10.0.0.50"}, {"ipAddress": "10.0.0.41"}]}]}
        e = self.ex([ok("application-gateway show", gw), ok("address-pool update", {}),
                     ok("application-gateway show", gw2), ok("address-pool update", {})])
        e.do("appgw-ip-add", {"appgw_id": agw, "pool": "web", "ip": "10.0.0.41"})
        e.do("appgw-ip-remove", {"appgw_id": agw, "pool": "web", "ip": "10.0.0.50"})
        upd = [c for c in self.r.calls if "update" in c]
        self.assertEqual(upd[0][upd[0].index("--servers") + 1:-2], ["10.0.0.50", "10.0.0.41"])
        self.assertEqual(upd[1][upd[1].index("--servers") + 1:-2], ["10.0.0.41"])
        with self.assertRaises(ValueError):  # never leave a pool without backends
            self.ex([ok("application-gateway show", gw)]).do("appgw-ip-remove", {"appgw_id": agw, "pool": "web", "ip": "10.0.0.50"})

    def test_dry_run_appgw_ip_remove_skips_empty_pool_check(self):
        # the matching appgw-ip-add ran earlier in the plan but, in a dry run, its write was
        # only planned: the live pool still shows just the source IP, so the removal would
        # look like it empties the pool even though the real add is queued right behind it
        agw = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/applicationGateways/agw"
        gw = {"backendAddressPools": [{"name": "web", "backendAddresses": [{"ipAddress": "10.0.0.50"}]}]}
        az = Az(runner=FakeRunner([ok("application-gateway show", gw)]), dry_run=True, echo=lambda m: None)
        e = Executor(az, FakeGuest(), "rg", health_check=lambda vm: False)
        e.do("appgw-ip-remove", {"appgw_id": agw, "pool": "web", "ip": "10.0.0.50"})
        self.assertEqual(len(az.planned), 1)

    def test_no_data_disk_means_no_guest_call(self):
        e = self.ex([])
        e.do("unmount", {"vm": "s", "luns": []})
        e.do("mount", {"vm": "t", "luns": []})
        self.assertEqual(self.g.scripts, [])

    def test_pool_add_and_appgw_ip_replace(self):
        e = self.ex([ok("nic show", nic()), ok("address-pool add", {}), ok("application-gateway show",
                     {"backendAddressPools": [{"name": "web", "backendAddresses": [{"ipAddress": "10.0.0.50"}, {"ipAddress": "10.0.0.9"}]}]}),
                     ok("address-pool update", {})])
        e.do("pool-add", {"nic_rg": "rg", "nic": "n", "ipconfig": "c", "pool_id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/loadBalancers/lb1/backendAddressPools/be"})
        e.do("appgw-ip-replace", {"appgw_id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/applicationGateways/agw", "pool": "web", "old": "10.0.0.50", "new": "10.0.0.41"})
        upd = self.r.calls[3]
        self.assertIn("10.0.0.41", upd)
        self.assertIn("10.0.0.9", upd)
        self.assertNotIn("10.0.0.50", upd)

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            self.ex([]).do("nope", {})

    def test_appgw_pool_add(self):
        e = self.ex([ok("nic show", nic()), ok("address-pool add", {})])
        e.do("appgw-pool-add", {"nic_rg": "rg", "nic": "n", "ipconfig": "c",
             "pool_id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/applicationGateways/agw/backendAddressPools/web"})
        self.assertEqual(self.r.calls[1], ["az", "network", "nic", "ip-config", "address-pool", "add",
                          "-g", "rg", "--nic-name", "n", "--ip-config-name", "c",
                          "--gateway-name", "agw", "--address-pool", "web", "-o", "json"])

    def test_appgw_pool_remove(self):
        e = self.ex([ok("nic show", nic(applicationGatewayBackendAddressPools=[{"id": AGW_POOL}])), ok("address-pool remove", {})])
        e.do("appgw-pool-remove", {"nic_rg": "rg", "nic": "n", "ipconfig": "c",
             "pool_id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/applicationGateways/agw/backendAddressPools/web"})
        self.assertEqual(self.r.calls[1], ["az", "network", "nic", "ip-config", "address-pool", "remove",
                          "-g", "rg", "--nic-name", "n", "--ip-config-name", "c",
                          "--gateway-name", "agw", "--address-pool", "web", "-o", "json"])

    def test_appgw_ip_replace_missing_pool_raises(self):
        e = self.ex([ok("application-gateway show",
                     {"backendAddressPools": [{"name": "other", "backendAddresses": []}]})])
        with self.assertRaises(ValueError):
            e.do("appgw-ip-replace", {"appgw_id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/applicationGateways/agw",
                 "pool": "web", "old": "10.0.0.50", "new": "10.0.0.41"})

    def bash_n(self, script):
        import subprocess
        r = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_mount_start_activates_vgs_checks_mounts_and_restarts(self):
        e = self.ex([])
        e.do("mount-start", {"vm": "t", "services": ["httpd"], "luns": [0, 2]})
        script = self.g.scripts[0][1]
        self.bash_n(script)
        self.assertLess(script.index("vgchange -ay"), script.index("mount -a"))
        # every fstab mount point on the moved LUNs must be mounted, else the step fails
        self.assertLess(script.index("mount -a"), script.index("findmnt"))
        self.assertIn("/etc/fstab", script)
        self.assertIn("PAYG2MLS_FAIL", script)
        self.assertIn("systemctl restart httpd", script)
        self.assertNotIn("systemctl start ", script)

    def test_mount_check_fails_only_for_unmounted_entries_of_the_moved_luns(self):
        import os
        import subprocess
        import tempfile
        from pathlib import Path
        from payg2mls.steps import _mount_script
        script = _mount_script([0])
        check = script[script.index("while read -r spec"):script.index("done < /etc/fstab") + len("done < /etc/fstab")]
        tmp = Path(tempfile.mkdtemp())
        fstab = tmp / "fstab"
        fstab.write_text("# comment\nUUID=os / xfs defaults 0 0\nUUID=data /data xfs defaults,nofail 0 2\n"
                         "/dev/sdc2 none swap defaults 0 0\n")
        bindir = tmp / "bin"
        bindir.mkdir()
        stubs = {"findfs": 'case "$1" in UUID=os) echo /dev/sda2;; UUID=data) echo /dev/sdc1;; *) exit 1;; esac',
                 "readlink": 'echo "$2"',
                 "findmnt": '[ "$3" = / ] || [ -e "%s/mounted" ]' % tmp}
        for name, body in stubs.items():
            (bindir / name).write_text("#!/bin/bash\n" + body + "\n")
            (bindir / name).chmod(0o755)
        env = dict(os.environ, PATH="%s:%s" % (bindir, os.environ["PATH"]))
        prog = "set -e\ndevs='/dev/sdc /dev/sdc1 /dev/sdc2'\n" + check.replace("/etc/fstab", str(fstab))
        r = subprocess.run(["bash", "-c", prog], capture_output=True, text=True, env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PAYG2MLS_FAIL /data", r.stdout)
        (tmp / "mounted").write_text("")
        r = subprocess.run(["bash", "-c", prog], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_unmount_uses_raw_mount_targets_and_ignores_swap(self):
        # lsblk MOUNTPOINT prints [SWAP] and escapes spaces as \x20; findmnt -l prints raw targets
        e = self.ex([])
        e.do("stop-unmount", {"vm": "s", "services": ["httpd"], "luns": [1]})
        script = self.g.scripts[0][1]
        self.bash_n(script)
        self.assertNotIn("MOUNTPOINT", script)
        self.assertIn("findmnt -ln -o TARGET -S", script)
        self.assertIn("IFS= read -r", script)


if __name__ == "__main__":
    unittest.main()
