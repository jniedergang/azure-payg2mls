"""One handler per step kind. Every Azure write first reads the current state and is
skipped when already in the wanted state: a step can be replayed after an interruption,
and rollback can undo a step left pending without knowing whether its write happened."""

# Only the data disks being moved are touched, found by their Azure LUN: RHEL images keep
# /var, /usr, /home and /tmp on LVM in the OS disk, which must never be unmounted.
_LUN_DEV = ('d=""; for i in $(seq 60); do d=$(readlink -e /dev/disk/azure/scsi1/lun$L '
            '|| readlink -e /dev/disk/azure/data/by-lun/$L) && break; sleep 2; done; '
            '[ -b "$d" ] || { echo "LUN $L not visible" >&2; exit 1; }')


_FIND_LUN = "d=$(readlink -e /dev/disk/azure/scsi1/lun$L || readlink -e /dev/disk/azure/data/by-lun/$L)"
# Mount targets of every device of a LUN (partitions, LVs), raw: findmnt -l neither escapes
# spaces (lsblk prints \x20) nor lists swap (lsblk prints [SWAP]).
_TARGETS = 'for x in $(lsblk -nrpo NAME "$d"); do findmnt -ln -o TARGET -S "$x" || true; done'


def _unmount_script(luns):
    # a disk already gone (resumed or partial run) has nothing left to unmount: no wait
    return ("sync\nfor L in %s; do %s || continue\n"
            "  %s | sort -r | while IFS= read -r m; do umount \"$m\"; done\n"
            "  pvs --noheadings -o vg_name $(lsblk -nrpo NAME $d) 2>/dev/null | sort -u | xargs -r vgchange -an\n"
            "done" % (" ".join(str(l) for l in luns), _FIND_LUN, _TARGETS))


def _mount_script(luns):
    """Wait for the LUNs, activate their volume groups, mount, then fail unless every
    fstab mount point backed by these LUNs is mounted (mount -a skips nofail entries
    silently, and the application would then write into the empty directory)."""
    ls = " ".join(str(l) for l in luns)
    return ("for L in %(ls)s; do %(wait)s; done\n"
            "for L in %(ls)s; do %(find)s\n"
            "  pvs --noheadings -o vg_name $(lsblk -nrpo NAME $d) 2>/dev/null | sort -u | xargs -r vgchange -ay\n"
            "done\n"
            "systemctl daemon-reload\nmount -a\n"
            "devs=$(for L in %(ls)s; do %(find)s; lsblk -nrpo NAME \"$d\"; done | xargs -r readlink -e)\n"
            "while read -r spec mp fstype rest; do\n"
            "  case \"$spec\" in ''|'#'*) continue ;; esac\n"
            "  if [ \"$fstype\" = swap ] || [ \"$mp\" = none ]; then continue; fi\n"
            "  dev=$(findfs \"$spec\" 2>/dev/null || readlink -e \"$spec\") || continue\n"
            "  dev=$(readlink -e \"$dev\") || continue\n"
            "  mp=$(printf '%%b' \"$mp\")\n"
            "  if printf '%%s\\n' $devs | grep -qxF \"$dev\" && ! findmnt -n --mountpoint \"$mp\" >/dev/null; then\n"
            "    echo \"PAYG2MLS_FAIL $mp (on a moved data disk) is not mounted\"; exit 1\n"
            "  fi\n"
            "done < /etc/fstab\n"
            "for L in %(ls)s; do %(find)s\n"
            "  %(targets)s | while IFS= read -r m; do restorecon -R \"$m\" 2>/dev/null || true; done\n"
            "done" % {"ls": ls, "wait": _LUN_DEV, "find": _FIND_LUN, "targets": _TARGETS})


def _rg(rid):
    p = rid.split("/")
    return p[p.index("resourceGroups") + 1]


def _name(rid, kind):
    p = rid.split("/")
    return p[p.index(kind) + 1]


def _same(a, b):
    return (a or "").lower() == (b or "").lower()


class Executor:
    def __init__(self, az, guest, rg, health_check=None):
        self.az, self.guest, self.rg, self.health_check = az, guest, rg, health_check

    def do(self, kind, args):
        handler = getattr(self, "_" + kind.replace("-", "_"), None)
        if handler is None:
            raise ValueError("unknown step kind: %s" % kind)
        handler(args)

    def _reading(self):
        # dry run: the earlier steps did not run, so the current state says nothing about
        # the state the step would meet; plan the write instead of reading
        return not getattr(self.az, "dry_run", False)

    def _data_disks(self, vm):
        if not self._reading():
            return None
        return self.az.json("vm", "show", "-g", self.rg, "-n", vm)["storageProfile"].get("dataDisks") or []

    def _ipconfig(self, a):
        if not self._reading():
            return None
        nic = self.az.json("network", "nic", "show", "-g", a["nic_rg"], "-n", a["nic"])
        c = next((c for c in nic["ipConfigurations"] if c["name"] == a["ipconfig"]), None)
        if c is None:
            raise ValueError("ip configuration %s not found on NIC %s" % (a["ipconfig"], a["nic"]))
        return c

    def _member(self, a, field, rid):
        """True/False: is rid in the ip configuration's field; None in dry run."""
        c = self._ipconfig(a)
        if c is None:
            return None
        return any(_same(x.get("id"), rid) for x in c.get(field) or [])

    def _ipc(self, a, *extra):
        return self.az.write("network", "nic", "ip-config", "update", "-g", a["nic_rg"], "--nic-name", a["nic"],
                             "-n", a["ipconfig"], *extra)

    def _stop_services(self, a):
        if a["services"]:
            self.guest.run(a["vm"], "systemctl stop %s" % " ".join(a["services"]))

    def _start_services(self, a):
        if a["services"]:
            self.guest.run(a["vm"], "systemctl start %s\nsystemctl is-active %s" % (" ".join(a["services"]), " ".join(a["services"])))

    # Combined guest steps: one run-command (about 30 s each on Azure) instead of two
    def _stop_unmount(self, a):
        parts = []
        if a.get("services"):
            parts.append("systemctl stop %s" % " ".join(a["services"]))
        if a.get("luns"):
            parts.append(_unmount_script(a["luns"]))
        if parts:
            self.guest.run(a["vm"], "\n".join(parts))

    def _mount_start(self, a):
        parts = []
        if a.get("luns"):
            parts.append(_mount_script(a["luns"]))
        if a.get("services"):
            # restart, not start: after the IP change reboot the units may already run on
            # the empty mount points, before the data disks were mounted
            svc = " ".join(a["services"])
            parts.append("systemctl restart %s\nsystemctl is-active %s" % (svc, svc))
        if parts:
            self.guest.run(a["vm"], "\n".join(parts))

    def _unmount(self, a):
        if a.get("luns"):
            self.guest.run(a["vm"], _unmount_script(a["luns"]))

    def _mount(self, a):
        if a.get("luns"):
            self.guest.run(a["vm"], _mount_script(a["luns"]))

    def _detach_disk(self, a):
        disks = self._data_disks(a["vm"])
        if disks is not None and not any(_same(d.get("name"), a["disk"]) for d in disks):
            return
        self.az.write("vm", "disk", "detach", "-g", self.rg, "--vm-name", a["vm"], "-n", a["disk"])

    def _attach_disk(self, a):
        disks = self._data_disks(a["vm"])
        if disks is not None and any(_same((d.get("managedDisk") or {}).get("id"), a["disk_id"]) for d in disks):
            return
        self.az.write("vm", "disk", "attach", "-g", self.rg, "--vm-name", a["vm"], "--name", a["disk_id"],
                      "--lun", str(a["lun"]), "--caching", a.get("caching") or "None")

    def _set_ip(self, a):
        # Azure reboots a running VM when its private IP changes; Dynamic keeps the address.
        c = self._ipconfig(a)
        if c is not None and c.get("privateIPAddress") == a["ip"] and c.get("privateIPAllocationMethod") == "Static":
            return
        self._ipc(a, "--private-ip-address", a["ip"], "--set", "privateIPAllocationMethod=Static")

    def _power(self, vm):
        return (self.az.json("vm", "show", "-g", self.rg, "-n", vm, "-d") or {}).get("powerState") if self._reading() else None

    def _vm_deallocate(self, a):
        # needed before changing the address of a secondary NIC (SecondaryNetworkInterfaceInUseCannotChangePrivateIPAddress)
        if self._power(a["vm"]) == "VM deallocated":
            return
        self.az.write("vm", "deallocate", "-g", self.rg, "-n", a["vm"])

    def _vm_start(self, a):
        if self._power(a["vm"]) == "VM running":
            return
        self.az.write("vm", "start", "-g", self.rg, "-n", a["vm"])

    def _move_public_ip(self, a):
        src, dst = self._ipconfig(a["src"]), self._ipconfig(a["dst"])

        def holds(c):
            return _same((c.get("publicIPAddress") or {}).get("id"), a["pip_id"])
        if dst is not None and holds(dst):
            return
        if src is None or holds(src):  # interrupted between the two writes: on neither NIC
            self._ipc(a["src"], "--remove", "publicIPAddress")
        self._ipc(a["dst"], "--public-ip-address", a["pip_id"])

    def _pool_add(self, a):
        pid = a["pool_id"]
        if self._member(a, "loadBalancerBackendAddressPools", pid) is True:
            return
        self.az.write("network", "nic", "ip-config", "address-pool", "add", "-g", a["nic_rg"], "--nic-name", a["nic"],
                      "--ip-config-name", a["ipconfig"], "--lb-name", _name(pid, "loadBalancers"),
                      "--address-pool", pid.rsplit("/", 1)[-1])

    def _pool_remove(self, a):
        pid = a["pool_id"]
        if self._member(a, "loadBalancerBackendAddressPools", pid) is False:
            return
        self.az.write("network", "nic", "ip-config", "address-pool", "remove", "-g", a["nic_rg"], "--nic-name", a["nic"],
                      "--ip-config-name", a["ipconfig"], "--lb-name", _name(pid, "loadBalancers"),
                      "--address-pool", pid.rsplit("/", 1)[-1])

    def _nat_add(self, a):
        rid = a["rule_id"]
        if self._member(a, "loadBalancerInboundNatRules", rid) is True:
            return
        self.az.write("network", "nic", "ip-config", "inbound-nat-rule", "add", "-g", a["nic_rg"], "--nic-name", a["nic"],
                      "--ip-config-name", a["ipconfig"], "--lb-name", _name(rid, "loadBalancers"),
                      "--inbound-nat-rule", rid.rsplit("/", 1)[-1])

    def _nat_remove(self, a):
        rid = a["rule_id"]
        if self._member(a, "loadBalancerInboundNatRules", rid) is False:
            return
        self.az.write("network", "nic", "ip-config", "inbound-nat-rule", "remove", "-g", a["nic_rg"], "--nic-name", a["nic"],
                      "--ip-config-name", a["ipconfig"], "--lb-name", _name(rid, "loadBalancers"),
                      "--inbound-nat-rule", rid.rsplit("/", 1)[-1])

    def _appgw_pool_add(self, a):
        pid = a["pool_id"]
        if self._member(a, "applicationGatewayBackendAddressPools", pid) is True:
            return
        self.az.write("network", "nic", "ip-config", "address-pool", "add", "-g", a["nic_rg"], "--nic-name", a["nic"],
                      "--ip-config-name", a["ipconfig"], "--gateway-name", _name(pid, "applicationGateways"),
                      "--address-pool", pid.rsplit("/", 1)[-1])

    def _appgw_pool_remove(self, a):
        pid = a["pool_id"]
        if self._member(a, "applicationGatewayBackendAddressPools", pid) is False:
            return
        self.az.write("network", "nic", "ip-config", "address-pool", "remove", "-g", a["nic_rg"], "--nic-name", a["nic"],
                      "--ip-config-name", a["ipconfig"], "--gateway-name", _name(pid, "applicationGateways"),
                      "--address-pool", pid.rsplit("/", 1)[-1])

    def _appgw_addrs(self, a):
        gw = self.az.json("network", "application-gateway", "show", "--ids", a["appgw_id"])
        pool = next((p for p in gw["backendAddressPools"] if p["name"] == a["pool"]), None)
        if pool is None:
            raise ValueError("Application Gateway pool %s not found" % a["pool"])
        return [x.get("ipAddress") or x.get("fqdn") for x in pool.get("backendAddresses") or []]

    def _appgw_set(self, a, addrs):
        self.az.write("network", "application-gateway", "address-pool", "update", "-g", _rg(a["appgw_id"]),
                      "--gateway-name", _name(a["appgw_id"], "applicationGateways"), "-n", a["pool"], "--servers", *addrs)

    def _appgw_ip_add(self, a):
        addrs = self._appgw_addrs(a)
        if a["ip"] not in addrs:
            self._appgw_set(a, addrs + [a["ip"]])

    def _appgw_ip_remove(self, a):
        addrs = self._appgw_addrs(a)
        if a["ip"] in addrs:
            rest = [x for x in addrs if x != a["ip"]]
            # Dry run: the matching appgw-ip-add is queued right behind this step but its
            # write was only planned, so the live pool still looks like it would end up empty.
            if not rest and self._reading():
                raise ValueError("removing %s would leave pool %s without backends" % (a["ip"], a["pool"]))
            self._appgw_set(a, rest)

    def _appgw_ip_replace(self, a):  # kept for runs recorded before appgw-ip-add/remove
        addrs = [a["new"] if x == a["old"] else x for x in self._appgw_addrs(a)]
        if a["new"] not in addrs:
            addrs.append(a["new"])
        self._appgw_set(a, addrs)

    def _health(self, a):
        if not self._reading():  # dry run: nothing was switched, the result would mean nothing
            return
        if self.health_check and not self.health_check(a["vm"]):
            raise RuntimeError("health check failed for %s" % a["vm"])
