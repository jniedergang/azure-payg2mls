import tempfile
import unittest
from pathlib import Path
from payg2mls import inventory

def write_inv(root, **files):
    root.mkdir(parents=True)
    defaults = {"os-release": "X", "version-id": "9.6", "packages": "", "packages-added": "", "units-enabled": "",
                "users": "", "groups": "", "system-users": "root\n", "etc-modified": "", "etc-unowned": "",
                "fstab": "", "listening": "", "firewall-open": "", "cron": "", "sysctl": "", "app-dirs": "",
                "pacemaker": "no"}
    defaults.update(files)
    for name, content in defaults.items():
        (root / name).write_text(content)
    return root


class DiffTest(unittest.TestCase):
    def setUp(self):
        t = Path(tempfile.mkdtemp())
        self.src = inventory.load(write_inv(t / "src",
            **{"packages": "bash\nhttpd\nredhat-release\nrhui-azure-rhel9\nnano\n",
               "packages-added": "httpd\n",
               "units-enabled": "httpd.service\nsshd.service\nrhsmcertd.service\n",
               "users": "app:1500:/home/app:/bin/bash\n", "groups": "app:1500:\n",
               "system-users": "root\napache\n",
               "etc-modified": "/etc/httpd/conf/httpd.conf\n/etc/rhsm/rhsm.conf\n",
               "fstab": "UUID=a / xfs defaults 0 0\nUUID=b /var xfs defaults 0 0\nUUID=c /data xfs defaults 0 2\n",
               "listening": "tcp 0.0.0.0:80 httpd\ntcp 0.0.0.0:22 sshd\n",
               "firewall-open": "public http\npublic ssh\n",
               "cron": "## /var/spool/cron/app\n*/5 * * * * date\n## /var/spool/cron/root\n0 * * * * rhui-update-client\n",
               "sysctl": "vm.swappiness = 10\n"}))
        self.dst = inventory.load(write_inv(t / "dst",
            **{"packages": "bash\nsll-release\n", "units-enabled": "sshd.service\n",
               "fstab": "UUID=z / xfs defaults 0 0\n", "listening": "tcp *:22 sshd\n",
               "firewall-open": "public ssh\n"}))
        self.d = inventory.diff(self.src, self.dst)

    def test_packages(self):
        self.assertEqual(self.d["packages_added"], ["httpd"])
        self.assertEqual(self.d["image_packages"], 1)  # nano; RHEL-only packages ignored

    def test_units_users_files(self):
        self.assertEqual(self.d["units"], ["httpd.service"])
        self.assertEqual(self.d["users"], ["app:1500:/home/app:/bin/bash"])
        self.assertEqual(self.d["groups"], ["app:1500:"])
        self.assertEqual(self.d["system_users"], ["apache"])
        self.assertEqual(self.d["etc_files"], ["/etc/httpd/conf/httpd.conf"])

    def test_fstab_ports_firewall_cron_sysctl(self):
        self.assertEqual(self.d["fstab"], ["UUID=c /data xfs defaults 0 2"])
        self.assertEqual(self.d["ports"], ["tcp 80"])
        self.assertEqual(self.d["firewall"], ["public http"])
        self.assertEqual(self.d["cron"], [{"user": "app", "lines": ["*/5 * * * * date"]}])
        self.assertEqual(self.d["sysctl"], ["vm.swappiness = 10"])
        self.assertTrue(inventory.has_gaps(self.d))

    def test_aligned(self):
        self.assertFalse(inventory.has_gaps(inventory.diff(self.src, self.src)))

    def test_load_refuses_incomplete(self):
        t = Path(tempfile.mkdtemp())
        (t / "os-release").write_text("X")
        with self.assertRaises(ValueError):
            inventory.load(t)


class CollectorScriptTest(unittest.TestCase):
    def test_script_is_shipped_and_valid_bash(self):
        import subprocess
        path = Path(inventory.__file__).parent / "inventory" / "collect.sh"
        self.assertTrue(path.exists())
        self.assertEqual(subprocess.run(["bash", "-n", str(path)]).returncode, 0)

    def test_users_line_emits_name_uid_gid_home_shell(self):
        # Extracts the real collect.sh users line and runs it against a fake
        # /etc/passwd, so this fails if the script's own awk program changes shape.
        import subprocess
        path = Path(inventory.__file__).parent / "inventory" / "collect.sh"
        line = next(l for l in path.read_text().splitlines() if l.startswith("awk -F:") and "/etc/passwd" in l
                    and '$out/users"' in l)
        passwd = Path(tempfile.mkdtemp()) / "passwd"
        passwd.write_text("app:x:1500:1501:App:/home/app:/bin/bash\nroot:x:0:0:root:/root:/bin/bash\n")
        cmd = line.replace("/etc/passwd", str(passwd)).replace("$out/users", "/dev/stdout")
        out = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "app:1500:1501:/home/app:/bin/bash")


class CollectCleanupTest(unittest.TestCase):
    def test_collect_removes_guest_files_and_keeps_no_etc_archive(self):
        import io
        import tarfile
        calls = {}

        class G:
            def run(self, vm, script):
                calls["run"] = script

            def fetch(self, vm, remote, staging, dest, cleanup=""):
                calls["cleanup"] = cleanup
                data = Path(tempfile.mkdtemp()) / "payg2mls-inv"
                write_inv(data)
                with tarfile.open(dest, "w:gz") as t:
                    t.add(data, arcname="payg2mls-inv")
                return Path(dest)

        out = inventory.collect(G(), None, "vm1", Path(tempfile.mkdtemp()) / "inv")
        self.assertTrue((out / "packages").exists())
        self.assertIn("rm -rf /var/tmp/payg2mls-", calls["cleanup"])
        self.assertNotIn("etc-changes", inventory.SCRIPT.read_text())


class AccountConflictTest(unittest.TestCase):
    def test_name_or_id_taken_on_target_goes_to_manual_review(self):
        t = Path(tempfile.mkdtemp())
        src = inventory.load(write_inv(t / "src",
            users="app:1500:1500:/home/app:/bin/bash\nops:1600:1600:/home/ops:/bin/bash\n"
                  "svc:1700:1700:/home/svc:/bin/bash\nnew:1800:1800:/home/new:/bin/bash\n",
            groups="app:1500:\nops:1600:\nnew:1800:\n"))
        dst = inventory.load(write_inv(t / "dst",
            users="app:1501:1501:/home/app:/bin/bash\nother:1600:1600:/home/o:/bin/bash\n",
            groups="app:1501:\nother:1600:\n", **{"system-users": "root\nsvc\n"}))
        d = inventory.diff(src, dst)
        self.assertEqual(d["users"], ["new:1800:1800:/home/new:/bin/bash"])
        self.assertEqual([u.split(":")[0] for u in d["users_conflict"]], ["app", "ops", "svc"])
        self.assertEqual(d["groups"], ["new:1800:"])
        self.assertEqual(d["groups_conflict"], ["app:1500:", "ops:1600:"])
        from payg2mls.target import manual_items, prepare_script
        self.assertNotIn("ops", prepare_script(dict(d, packages_added=[], cron=[], sysctl=[], firewall=[], fstab=[], units=[])))
        self.assertTrue(any("ops" in m for m in manual_items(d)))


class UserPrimaryGroupConflictTest(unittest.TestCase):
    """A user whose primary GID is a group sent to groups_conflict would fail its own
    'useradd -g <gid>' on the target: it must go to users_conflict too, not be replayed."""

    def test_user_whose_primary_group_conflicts_also_goes_to_users_conflict(self):
        t = Path(tempfile.mkdtemp())
        src = inventory.load(write_inv(t / "src",
            users="bob:1900:2000:/home/bob:/bin/bash\n", groups="shared:2000:\n"))
        dst = inventory.load(write_inv(t / "dst", groups="other:2000:\n"))  # same GID, different name
        d = inventory.diff(src, dst)
        self.assertEqual(d["groups_conflict"], ["shared:2000:"])
        self.assertEqual(d["users"], [])
        self.assertEqual(d["users_conflict"], ["bob:1900:2000:/home/bob:/bin/bash"])


class OsDiskAppDirsTest(unittest.TestCase):
    """I10: only directories on the OS disk count; a data disk mounted at /var/lib/mysql does not."""

    def test_only_directories_backed_by_the_os_disk_are_measured(self):
        import os
        import subprocess
        text = inventory.SCRIPT.read_text()
        block = text[text.index("# app-dirs begin"):text.index("# app-dirs end")]
        t = Path(tempfile.mkdtemp())
        for d in ("opt/app", "var/lib/mysql"):
            (t / d).mkdir(parents=True)
        bindir = t / "bin"
        bindir.mkdir()
        stubs = {
            # / and /opt on LVM in the OS disk (sda), /var/lib/mysql on a data disk (sdc)
            "findmnt": 'case "$4" in */var/lib/mysql) echo /dev/sdc1;; *) echo /dev/mapper/rootvg-rootlv;; esac',
            "lsblk": 'case "${@: -1}" in /dev/sdc1) printf "/dev/sdc1 part\\n/dev/sdc disk\\n";; '
                     '*) printf "/dev/mapper/rootvg-rootlv lvm\\n/dev/sda4 part\\n/dev/sda disk\\n";; esac',
            "du": 'echo -e "5368709120\\t${@: -1}"',
        }
        for name, body in stubs.items():
            (bindir / name).write_text("#!/bin/bash\n" + body + "\n")
            (bindir / name).chmod(0o755)
        prog = "out=%s\n" % t + block.replace("/opt/* /srv/* /home/* /var/lib/*", "%s/opt/* %s/var/lib/*" % (t, t))
        env = dict(os.environ, PATH="%s:%s" % (bindir, os.environ["PATH"]))
        r = subprocess.run(["bash", "-c", prog], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = (t / "app-dirs").read_text().splitlines()
        self.assertEqual(lines, ["5368709120\t%s/opt/app" % t])


class UserGidFormatTest(unittest.TestCase):
    def test_five_field_users_diff_preserves_gid(self):
        t = Path(tempfile.mkdtemp())
        src = inventory.load(write_inv(t / "src", users="app:1500:1501:/home/app:/bin/bash\n"))
        dst = inventory.load(write_inv(t / "dst"))
        d = inventory.diff(src, dst)
        self.assertEqual(d["users"], ["app:1500:1501:/home/app:/bin/bash"])

    def test_diff_still_keys_on_name_and_uid_with_gid_present(self):
        t = Path(tempfile.mkdtemp())
        src = inventory.load(write_inv(t / "src", users="app:1500:1501:/home/app:/bin/bash\n"))
        dst = inventory.load(write_inv(t / "dst", users="app:1500:1501:/home/app:/bin/bash\n"))
        d = inventory.diff(src, dst)
        self.assertEqual(d["users"], [])


if __name__ == "__main__":
    unittest.main()


class UnitOwnershipTest(unittest.TestCase):
    """Bench 2026-12-03: replaying every unit enabled on a RHEL image (multipathd, tuned,
    nm-cloud-setup...) onto the MLS target is noise and risk. Only units shipped by packages
    added after deployment, or unit files owned by no package, are enabled automatically."""

    def test_image_default_units_go_to_manual_review(self):
        t = Path(tempfile.mkdtemp())
        src = inventory.load(write_inv(t / "src", **{
            "packages-added": "httpd\n",
            "units-enabled": "httpd.service\nmultipathd.service\nmyapp.service\n",
            "units-owner": "httpd.service httpd\nmultipathd.service device-mapper-multipath\nmyapp.service -\n"}))
        dst = inventory.load(write_inv(t / "dst"))
        d = inventory.diff(src, dst)
        self.assertEqual(d["units"], ["httpd.service", "myapp.service"])
        self.assertEqual(d["units_manual"], ["multipathd.service"])

    def test_without_owner_file_every_unit_is_replayed(self):
        t = Path(tempfile.mkdtemp())
        src = inventory.load(write_inv(t / "src", **{"units-enabled": "multipathd.service\n"}))
        d = inventory.diff(src, inventory.load(write_inv(t / "dst")))
        self.assertEqual(d["units"], ["multipathd.service"])
        self.assertEqual(d["units_manual"], [])

    def test_collector_records_unit_owner(self):
        self.assertIn("units-owner", inventory.SCRIPT.read_text())


class OsAnalysisTest(unittest.TestCase):
    """What a package diff does not see: files outside packages, pip modules, containers,
    SELinux customizations, CA anchors, packages from third-party vendors."""
    def inv(self, root, **files):
        return inventory.load(write_inv(Path(tempfile.mkdtemp()) / root, **files))

    def setUp(self):
        self.src = self.inv("src", **{
            "packages": "bash\nhttpd\nzabbix-agent\n",
            "local-files": "/opt/app 120 5242880\n/usr/local/bin 3 4096\n",
            "pip": "requests-2.31.0\nPyYAML-6.0.1\n",
            "containers": "podman web docker.io/library/nginx:1.27 Up 3 days\n",
            "selinux": "Enforcing\nhttpd_can_network_connect (on , on) Allow httpd to can network connect\n"
                       "/data/www(/.*)? all files system_u:object_r:httpd_sys_content_t:s0\n",
            "ca-anchors": "corp-root.pem\n",
            "packages-vendor": "zabbix-agent\tZabbix LLC\nbash\tRed Hat, Inc.\n"})
        self.dst = self.inv("dst", **{
            "packages": "bash\n", "local-files": "/usr/local/bin 3 4096\n", "pip": "requests-2.32.0\n",
            "selinux": "Permissive\n", "packages-vendor": ""})
        self.d = inventory.diff(self.src, self.dst)

    def test_files_outside_packages_by_directory(self):
        self.assertEqual(self.d["local_files"], ["/opt/app: 120 files, 5.0 MiB"])

    def test_pip_modules_by_name(self):
        self.assertEqual(self.d["pip"], ["PyYAML-6.0.1"])  # requests is there, in another version

    def test_containers_selinux_anchors_vendors(self):
        self.assertEqual(self.d["containers"], ["podman web docker.io/library/nginx:1.27 Up 3 days"])
        self.assertEqual(self.d["selinux"], ["mode: Enforcing on the source, Permissive on the target",
                                             "httpd_can_network_connect (on , on) Allow httpd to can network connect",
                                             "/data/www(/.*)? all files system_u:object_r:httpd_sys_content_t:s0"])
        self.assertEqual(self.d["ca_anchors"], ["corp-root.pem"])
        self.assertEqual(self.d["vendor_packages"], ["zabbix-agent (Zabbix LLC)"])
        self.assertTrue(inventory.has_gaps(self.d))

    def test_aligned_and_older_inventories(self):
        self.assertFalse(inventory.has_gaps(inventory.diff(self.src, self.src)))
        old = self.inv("old")  # collected before these files existed
        d = inventory.diff(old, old)
        self.assertEqual([d[k] for k in ("local_files", "pip", "containers", "selinux", "ca_anchors", "vendor_packages")], [[]] * 6)

    def test_manual_review_lists_them(self):
        from payg2mls.target import manual_items
        base = {k: [] for k in ("etc_files", "system_users", "ports", "fstab")}
        items = "\n".join(manual_items(dict(base, **self.d)))
        for needle in ("/opt/app", "PyYAML", "nginx", "SELinux", "corp-root.pem", "Zabbix LLC"):
            self.assertIn(needle, items)


class InterfaceBindingTest(unittest.TestCase):
    """Configuration tied to an interface name or a MAC address: the target has new MACs
    and its interfaces may not carry the same names, so these go to manual review."""
    def test_bindings_missing_on_the_target(self):
        mk = lambda name, content: inventory.load(write_inv(Path(tempfile.mkdtemp()) / name, **{"iface-bindings": content}))
        src = mk("src", "firewalld zone=internal eth1\nnm /etc/NetworkManager/system-connections/back.nmconnection "
                        "mac-address=00:0d:3a:aa:bb:cc\nref /etc/systemd/system/app.service eth1\n")
        dst = mk("dst", "firewalld zone=internal eth1\n")
        d = inventory.diff(src, dst)
        self.assertEqual(d["iface_bindings"], [
            "nm /etc/NetworkManager/system-connections/back.nmconnection mac-address=00:0d:3a:aa:bb:cc",
            "ref /etc/systemd/system/app.service eth1"])
        from payg2mls.target import manual_items
        base = {k: [] for k in ("etc_files", "system_users", "ports", "fstab")}
        items = manual_items(dict(base, iface_bindings=d["iface_bindings"]))
        self.assertTrue(all("interface" in i for i in items))
        self.assertIn("mac-address", items[0])
