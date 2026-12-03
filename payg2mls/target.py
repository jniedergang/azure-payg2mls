"""Create the MLS target VM and replay the safe configuration items on it."""
import shlex
from pathlib import Path

from payg2mls.facts import layout


def _groups(nics):
    """Source NICs in canonical order, each with its IP configurations in canonical order."""
    out = []
    for nic, ipc in layout(nics or []):
        if not out or out[-1][0] is not nic:
            out.append((nic, []))
        out[-1][1].append(ipc)
    return out


def _asg_args(ipc):
    return ["--asgs"] + ipc["asgs"] if ipc.get("asgs") else []


def create_target(az, guest, f, urn, name, park_ip, ssh_key, register_script):
    """Create the MLS VM with the source network layout: same NICs, subnets, NSGs, ASGs and
    IP configurations. The primary IP configuration starts on the parking IP; the others
    get a dynamic address until the cutover moves the source addresses over."""
    rg = _rg(f["vm"])
    groups = _groups(f.get("nics"))
    pnic, pipcs = groups[0] if groups else ({}, [{}])
    args = ["vm", "create", "-g", rg, "-n", name, "--image", urn,
            "-l", f["location"], "--size", f["size"], "--subnet", pipcs[0].get("subnet_id") or f["subnet_id"],
            "--private-ip-address", park_ip,
            "--public-ip-address", "", "--nsg", pnic.get("nsg_id") or "", "--admin-username", "azureuser",
            "--ssh-key-values", str(ssh_key), "--security-type", f["security_type"],
            "--tags", "payg2mls-source=%s" % f["vm"]["name"]] + _asg_args(pipcs[0])
    if pnic.get("accelerated_networking") is not None:
        args += ["--accelerated-networking", "true" if pnic["accelerated_networking"] else "false"]
    if f.get("zone"):
        args += ["--zone", f["zone"]]
    az.write(*args)
    extra = len(pipcs) > 1 or len(groups) > 1
    if extra:
        if az.dry_run:  # Azure names the NIC of a new VM <name>VMNic
            tnic = {"name": name + "VMNic", "rg": rg, "id": name + "VMNic"}
        else:
            _, t, lay = _read_target(az, rg, name)
            tnic = lay[0][0]
        for ipc in pipcs[1:]:
            az.write("network", "nic", "ip-config", "create", "-g", tnic["rg"], "--nic-name", tnic["name"],
                     "-n", ipc["name"], "--subnet", ipc["subnet_id"], *_asg_args(ipc))
        added = []
        for i, (nic, ipcs) in enumerate(groups[1:], 1):
            nname = "%s-nic%02d" % (name, i)
            nargs = ["network", "nic", "create", "-g", rg, "-n", nname, "-l", f["location"], "--subnet", ipcs[0]["subnet_id"],
                     "--tags", "payg2mls-source=%s" % f["vm"]["name"]] + _asg_args(ipcs[0])
            if nic.get("nsg_id"):
                nargs += ["--network-security-group", nic["nsg_id"]]
            nargs += ["--accelerated-networking", "true" if nic.get("accelerated_networking") else "false"]
            az.write(*nargs)
            for ipc in ipcs[1:]:
                az.write("network", "nic", "ip-config", "create", "-g", rg, "--nic-name", nname,
                         "-n", ipc["name"], "--subnet", ipc["subnet_id"], *_asg_args(ipc))
            added.append(nname)
        if added:  # a NIC can only be added to a deallocated VM
            az.write("vm", "deallocate", "-g", rg, "-n", name)
            az.write("vm", "nic", "add", "-g", rg, "--vm-name", name, "--nics", *added, "--primary-nic", tnic["id"])
            az.write("vm", "start", "-g", rg, "-n", name)
    if az.dry_run:  # the VM above was never actually created: nothing to read back or register
        return None
    _, t, lay = _read_target(az, rg, name)
    if len(lay) != max(1, sum(len(x[1]) for x in groups)):
        raise RuntimeError("%s has %d IP configurations after creation, the source %d" % (name, len(lay), sum(len(x[1]) for x in groups)))
    _tag_sources(t, f)
    if register_script:
        guest.run(name, Path(register_script).read_text(encoding="utf-8"))
    return t


def _tag_sources(t, f):
    if "pairs" in t:
        for p, (nic, ipc) in zip(t["pairs"], layout(f["nics"])):
            p["src_nic"], p["src_ipconfig"] = nic["name"], ipc["name"]


def _ids_lower(ids):
    return sorted(i.lower() for i in ids or [])


def adopt_target(az, guest, rg, name, subnet_id, register_script, source=None):
    """Use an MLS VM created outside payg2mls (portal, Terraform...) as the target. Read only,
    apart from the optional registration script. The target must have the source layout
    (same number of NICs and IP configurations, matched in canonical order, each in the
    subnet of its source). With the source facts, network security differences come back
    as t["warnings"]: the operator built that VM on purpose."""
    vm, t, lay = _read_target(az, rg, name)
    publisher = ((vm.get("storageProfile") or {}).get("imageReference") or {}).get("publisher") or ""
    if publisher.lower() == "redhat":
        raise RuntimeError("%s comes from a Red Hat image: it would keep the Red Hat meter" % name)
    src = layout(source["nics"]) if source is not None and source.get("nics") else []
    if src and (len(src) != len(lay) or len({id(n) for n, _ in src}) != len({id(n) for n, _ in lay})):
        raise RuntimeError("%s has %d NIC(s) and %d IP configuration(s), the source %d and %d: build the same layout"
                           % (name, len({id(n) for n, _ in lay}), len(lay), len({id(n) for n, _ in src}), len(src)))
    for i, (_, tc) in enumerate(lay[:len(src) or 1]):
        want = (src[i][1].get("subnet_id") if src else None) or subnet_id
        if (tc.get("subnet_id") or "").lower() != want.lower():
            raise RuntimeError("%s IP configuration %s is not in the source subnet %s" % (name, tc["name"], want))
    if src:
        multi = len(src) > 1
        warnings, seen = [], set()
        for (sn, sc), (tn, tc) in zip(src, lay):
            who = "%s/%s: " % (sn.get("name"), sc.get("name")) if multi else ""
            if id(sn) not in seen:  # NSG once per NIC
                seen.add(id(sn))
                t_nsg = tn.get("nsg_id")
                if (sn.get("nsg_id") or "").lower() != (t_nsg or "").lower():
                    warnings.append("%sNIC NSG differs from the source: source %s, target %s"
                                    % ("%s: " % sn.get("name") if multi else "", sn.get("nsg_id") or "none", t_nsg or "none"))
            if _ids_lower(sc.get("asgs")) != _ids_lower(tc["asgs"]):
                warnings.append("%sapplication security groups differ from the source: source %s, target %s"
                                % (who, ", ".join(sc.get("asgs") or []) or "none", ", ".join(tc["asgs"]) or "none"))
        if warnings:
            t["warnings"] = warnings
        _tag_sources(t, source)
    if register_script:
        guest.run(name, Path(register_script).read_text(encoding="utf-8"))
    return t


def _read_target(az, rg, name):
    """(vm, target dict, layout). The target dict keeps the primary nic/ipconfig fields and,
    when the VM has more than one IP configuration, "pairs" in canonical layout order."""
    vm = az.json("vm", "show", "-g", rg, "-n", name)
    refs = vm["networkProfile"]["networkInterfaces"]
    nics = []
    for ref in refs:
        nic = az.json("network", "nic", "show", "--ids", ref["id"])
        cs = nic["ipConfigurations"]
        nics.append({"id": nic["id"], "name": nic["name"], "rg": _rg_id(nic["id"]),
                     "primary": bool(ref.get("primary", len(refs) == 1)),
                     "nsg_id": (nic.get("networkSecurityGroup") or {}).get("id"),
                     "ipconfigs": [{"name": c["name"], "primary": bool(c.get("primary", len(cs) == 1)),
                                    "private_ip": c["privateIPAddress"], "subnet_id": (c.get("subnet") or {}).get("id"),
                                    "asgs": [x["id"] for x in c.get("applicationSecurityGroups") or []]} for c in cs]})
    lay = layout(nics)
    pnic, pipc = lay[0]
    t = {"name": name, "nic_id": pnic["id"], "nic_name": pnic["name"], "nic_rg": pnic["rg"],
         "ipconfig": pipc["name"], "private_ip": pipc["private_ip"]}
    if len(lay) > 1:
        t["pairs"] = [{"nic_rg": n["rg"], "nic": n["name"], "ipconfig": c["name"], "private_ip": c["private_ip"]} for n, c in lay]
    return vm, t, lay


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
    items += ["Files no package owns, on the OS disk: %s; copy them or reinstall the software that wrote them" % x
              for x in d.get("local_files", [])]
    items += ["Python module %s was installed with pip, not as a package: reinstall it on the target" % x
              for x in d.get("pip", [])]
    items += ["Container %s: install the container engine on the target and recreate it (image, volumes, unit)" % x
              for x in d.get("containers", [])]
    items += ["SELinux customization missing on the target: %s" % x for x in d.get("selinux", [])]
    items += ["Trusted CA certificate %s (/etc/pki/ca-trust/source/anchors): copy it, then run update-ca-trust" % x
              for x in d.get("ca_anchors", [])]
    items += ["Package %s is not installed on the target: configure its vendor repository there "
              "(prepare installs it only if a repository provides it)" % x for x in d.get("vendor_packages", [])]
    items += ["Configuration tied to a network interface name or MAC address (the target has new MACs; "
              "check that the interface names match): %s" % x for x in d.get("iface_bindings", [])]
    return items
