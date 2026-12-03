"""Turn facts and the guest inventory into an assessment."""
from payg2mls.facts import layout, mls_offer

OS_DISK_DATA_LIMIT = 1 << 30  # 1 GiB in an application directory on the OS disk
DIRECT_IP_S = 120             # e2e bench 2026-12-03: 83 to 89 s client-visible (two IP changes, reboots)
FRONTEND_DISKS_S = 120        # e2e bench: 93 to 98 s, data disks move while the application is stopped
FRONTEND_S = 30               # no data disk: only the backend pool switch
SECONDARY_NIC_S = 150         # direct-IP with several NICs: e2e bench 2026-12-03, 247 s against 119 s with one NIC (both VMs deallocated)
EXTRA_IP_S = 15               # per extra IP configuration on the direct-IP path (two more IP updates); not measured yet


def _frontend(f):
    pools = any(c["lb_pools"] or c["nat_rules"] or c["appgw_pools"] for n in f["nics"] for c in n["ipconfigs"])
    return pools or bool(f["appgw_ip_pools"])


def evaluate(f, inv, app_stop_start_s=60):
    blockers, warnings = [], []
    try:
        major = int(inv["version"].split(".")[0])
    except (ValueError, KeyError):
        major = None
    offer = None
    try:
        offer = mls_offer(major)
    except (ValueError, TypeError):
        if major is None:
            blockers.append("EL version could not be determined from the guest (version-id %r)" % inv.get("version", ""))
        else:
            blockers.append("EL%s is not supported (MLS offers exist for EL8, EL9, EL10)" % major)
    if inv.get("pacemaker"):
        blockers.append("Pacemaker cluster detected: HA conversion is not automated in v1 "
                        "(needs the MLS High Availability extension, node-by-node procedure)")
    for line in inv.get("app-dirs", []):
        size, _, path = line.partition("\t")
        if size.isdigit() and int(size) >= OS_DISK_DATA_LIMIT:
            blockers.append("%s holds %.1f GiB on the OS disk: copy it to a data disk first (rsync plan in report)"
                            % (path, int(size) / (1 << 30)))
    if f["verdict"] != "rhel-payg":
        warnings.append("Source image verdict is %s: no Red Hat software meter is expected" % f["verdict"])
    for n in f["nics"]:
        for c in n["ipconfigs"]:
            if c["allocation"] == "Dynamic":
                warnings.append("%s/%s uses a Dynamic IP: it will be made Static on the target" % (n["name"], c["name"]))
    if f["security_type"] == "TrustedLaunch":
        warnings.append("Source uses Trusted Launch: the MLS catalogue image supports it, the target keeps it")
    count = sum(len(n["ipconfigs"]) for n in f["nics"])
    if count > 1:
        warnings.append("%d IP configurations on %d NIC(s): the target gets the same layout, but the guest must bring up "
                        "every address (secondary NICs by DHCP, secondary IP configurations through nm-cloud-setup or a "
                        "static configuration): check them all after the cutover" % (count, len(f["nics"])))
    path = "frontend" if _frontend(f) else "direct-ip"
    if path == "frontend" and count > 1:
        for n in f["nics"]:
            for c in n["ipconfigs"]:
                in_pool = c["lb_pools"] or c["nat_rules"] or c["appgw_pools"] or any(
                    p["ip"] == c["private_ip"] for p in f["appgw_ip_pools"])
                if not in_pool:
                    warnings.append("%s/%s is in no front end pool: the front-end path leaves its address on the source "
                                    "and the target keeps its own" % (n["name"], c["name"]))
    if path == "direct-ip":
        estimate = app_stop_start_s + DIRECT_IP_S + EXTRA_IP_S * max(0, count - 1) + SECONDARY_NIC_S * (len(f["nics"]) > 1)
    else:
        estimate = app_stop_start_s + (FRONTEND_DISKS_S if f["data_disks"] else FRONTEND_S)
    nic, ipc = layout(f["nics"])[0] if f["nics"] else ({}, {})
    return {"verdict": f["verdict"], "el_major": major, "mls_offer": offer, "path": path,
            "blockers": blockers, "warnings": warnings, "estimate_s": estimate,
            "summary": {"size": f["size"], "location": f["location"], "zone": f["zone"],
                        "data_disks": len(f["data_disks"]), "nics": len(f["nics"]), "ip_configurations": count, "path": path, "estimate_s": estimate,
                        "nsg": nic.get("nsg_id"), "asgs": ipc.get("asgs", []),
                        "accelerated_networking": nic.get("accelerated_networking")}}
