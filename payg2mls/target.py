"""Create the MLS target VM and replay the safe configuration items on it."""
import shlex
from pathlib import Path


def _source_network(f):
    """NSG id, ASG ids and accelerated networking of the source NIC (None for facts
    recorded before they were collected)."""
    nic = (f.get("nics") or [{}])[0]
    asgs = ((nic.get("ipconfigs") or [{}])[0]).get("asgs") or []
    return nic.get("nsg_id"), asgs, nic.get("accelerated_networking")


def create_target(az, guest, f, urn, name, park_ip, ssh_key, register_script):
    nsg, asgs, accel = _source_network(f)
    args = ["vm", "create", "-g", _rg(f["vm"]), "-n", name, "--image", urn,
            "-l", f["location"], "--size", f["size"], "--subnet", f["subnet_id"], "--private-ip-address", park_ip,
            "--public-ip-address", "", "--nsg", nsg or "", "--admin-username", "azureuser",
            "--ssh-key-values", str(ssh_key), "--security-type", f["security_type"],
            "--tags", "payg2mls-source=%s" % f["vm"]["name"]]
    if asgs:
        args += ["--asgs"] + asgs
    if accel is not None:
        args += ["--accelerated-networking", "true" if accel else "false"]
    if f.get("zone"):
        args += ["--zone", f["zone"]]
    az.write(*args)
    if az.dry_run:  # the VM above was never actually created: nothing to read back or register
        return None
    _, t, _, _ = _read_target(az, _rg(f["vm"]), name)
    if register_script:
        guest.run(name, Path(register_script).read_text(encoding="utf-8"))
    return t


def _ids_lower(ids):
    return sorted(i.lower() for i in ids or [])


def adopt_target(az, guest, rg, name, subnet_id, register_script, source=None):
    """Use an MLS VM created outside payg2mls (portal, Terraform...) as the target. Read only,
    apart from the optional registration script. With the source facts, network security
    differences come back as t["warnings"]: the operator built that VM on purpose."""
    vm, t, subnet, nic = _read_target(az, rg, name)
    publisher = ((vm.get("storageProfile") or {}).get("imageReference") or {}).get("publisher") or ""
    if publisher.lower() == "redhat":
        raise RuntimeError("%s comes from a Red Hat image: it would keep the Red Hat meter" % name)
    if (subnet or "").lower() != subnet_id.lower():
        raise RuntimeError("%s is not in the source subnet %s" % (name, subnet_id))
    if source is not None:
        warnings = []
        nsg, asgs, _ = _source_network(source)
        t_nsg = (nic.get("networkSecurityGroup") or {}).get("id")
        if (nsg or "").lower() != (t_nsg or "").lower():
            warnings.append("NIC NSG differs from the source: source %s, target %s" % (nsg or "none", t_nsg or "none"))
        t_asgs = [x["id"] for x in nic["ipConfigurations"][0].get("applicationSecurityGroups") or []]
        if _ids_lower(asgs) != _ids_lower(t_asgs):
            warnings.append("application security groups differ from the source: source %s, target %s"
                            % (", ".join(asgs) or "none", ", ".join(t_asgs) or "none"))
        if warnings:
            t["warnings"] = warnings
    if register_script:
        guest.run(name, Path(register_script).read_text(encoding="utf-8"))
    return t


def _read_target(az, rg, name):
    vm = az.json("vm", "show", "-g", rg, "-n", name)
    nic = az.json("network", "nic", "show", "--ids", vm["networkProfile"]["networkInterfaces"][0]["id"])
    ipc = nic["ipConfigurations"][0]
    t = {"name": name, "nic_id": nic["id"], "nic_name": nic["name"], "nic_rg": _rg_id(nic["id"]),
         "ipconfig": ipc["name"], "private_ip": ipc["privateIPAddress"]}
    return vm, t, (ipc.get("subnet") or {}).get("id"), nic


def _rg_id(rid):
    p = rid.split("/")
    return p[p.index("resourceGroups") + 1]


def _rg(vm):
    return vm.get("resourceGroup") or _rg_id(vm["id"])


def prepare_script(d):
    q = shlex.quote
    out = []
    if d["packages_added"]:
        out.append("dnf -y install %s" % " ".join(q(p) for p in d["packages_added"]))
    for g in d["groups"]:
        name, gid = g.split(":")[:2]
        out.append("getent group %s >/dev/null || groupadd -g %s %s" % (q(name), gid, q(name)))
    for u in d["users"]:
        parts = u.split(":")
        if len(parts) >= 5:
            name, uid, gid, home, shell = parts[:5]
            gflag = "-g %s " % gid
        else:  # pre-gid inventory format: let useradd pick the default primary group
            name, uid, home, shell = parts[:4]
            gflag = ""
        out.append("id %s >/dev/null 2>&1 || useradd -u %s %s-d %s -s %s -m %s"
                   % (q(name), uid, gflag, q(home), q(shell), q(name)))
    for c in d["cron"]:
        for line in c["lines"]:
            out.append("crontab -u %s -l 2>/dev/null | grep -qxF -e %s || "
                       "( crontab -u %s -l 2>/dev/null; printf '%%s\\n' %s ) | crontab -u %s -"
                       % (q(c["user"]), q(line), q(c["user"]), q(line), q(c["user"])))
    for line in d["sysctl"]:
        out.append("grep -qxF -e %s /etc/sysctl.d/90-payg2mls.conf 2>/dev/null || printf '%%s\\n' %s >> /etc/sysctl.d/90-payg2mls.conf"
                   % (q(line), q(line)))
    if d["sysctl"]:
        out.append("sysctl -q -p /etc/sysctl.d/90-payg2mls.conf")
    for fw in d["firewall"]:
        zone, item = fw.split(" ", 1)
        flag = "--add-port" if "/" in item else "--add-service"
        out.append("firewall-cmd --permanent --zone=%s %s=%s" % (q(zone), flag, q(item)))
    if d["firewall"]:
        out.append("firewall-cmd --reload")
    fstab_written = False
    for line in d["fstab"]:
        parts = line.split()
        if len(parts) < 4:  # too short to replay safely; flagged by manual_items() instead
            continue
        opts = parts[3] if "nofail" in parts[3] else parts[3] + ",nofail"
        entry = " ".join(parts[:3] + [opts] + parts[4:])
        out.append("mkdir -p %s; grep -qF %s /etc/fstab || echo %s >> /etc/fstab" % (q(parts[1]), q(parts[0]), q(entry)))
        fstab_written = True
    if fstab_written:
        out.append("systemctl daemon-reload")
    for unit in d["units"]:
        out.append("systemctl list-unit-files %s --no-legend | grep -q . && systemctl enable %s || echo 'unit %s not installed'"
                   % (q(unit), q(unit), unit))
    return "\n".join(out) + "\n"


def manual_items(d):
    items = ["Review and port /etc file: %s" % f for f in d["etc_files"]]
    items += ["System account %s exists on the source only (usually created by a package)" % u for u in d["system_users"]]
    items += ["Unit %s is enabled on the source but comes with the image: enable it on the target only if needed" % x
              for x in d.get("units_manual", [])]
    items += ["Account %s: its name or UID is already used on the target with another pairing, reconcile by hand"
              % u.split(":")[0] for u in d.get("users_conflict", [])]
    items += ["Group %s: its name or GID is already used on the target with another pairing, reconcile by hand"
              % g.split(":")[0] for g in d.get("groups_conflict", [])]
    items += ["Port %s listens on the source only (check after cutover)" % p for p in d["ports"]]
    items += ["fstab entry has too few fields to replay automatically, add manually: %s" % l
              for l in d["fstab"] if len(l.split()) < 4]
    return items
