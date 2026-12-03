"""Facts about the source VM, read only."""

MLS_PUBLISHER = "susellc"


def image_verdict(vm):
    if (vm.get("licenseType") or "").upper() == "RHEL_BYOS":
        return "rhel-byos"
    ref = (vm.get("storageProfile") or {}).get("imageReference") or {}
    if not ref.get("publisher"):
        return "custom"
    if ref["publisher"].lower() == "redhat":
        return "rhel-payg"
    return "other"


def mls_offer(major):
    if major not in (8, 9, 10):
        raise ValueError("no MLS offer for EL%s" % major)
    return "suse-mls-%d-byos" % major


def latest_mls_urn(az, location, major):
    images = az.json("vm", "image", "list", "--all", "-l", location, "-p", MLS_PUBLISHER,
                     "-f", mls_offer(major), "-s", "gen2")
    if not images:
        raise ValueError("no %s image in %s" % (mls_offer(major), location))
    return max(images, key=lambda i: tuple(int(x) for x in i["version"].split(".")))["urn"]


def _rg_of(resource_id):
    parts = resource_id.split("/")
    return parts[parts.index("resourceGroups") + 1]


def _ids(items):
    return [i["id"] for i in (items or [])]


def layout(nics):
    """(nic, ipconfig) pairs in canonical order. NICs: primary first, then in the order of the
    VM's NIC list, which is the order the guest names them (eth1, eth2...). IP configurations
    of a NIC: primary first, then by name (they all live on the same guest interface)."""
    def ordered(items, by_name):
        if not any("primary" in x for x in items):
            return list(items)
        key = (lambda x: (not x.get("primary", False), x["name"])) if by_name else (lambda x: not x.get("primary", False))
        return sorted(items, key=key)  # stable: equal keys keep the list order
    return [(n, c) for n in ordered(nics, False) for c in ordered(n["ipconfigs"], True)]


def collect(az, rg, name):
    vm = az.json("vm", "show", "-g", rg, "-n", name)
    sp = vm["storageProfile"]
    sec = (vm.get("securityProfile") or {}).get("securityType") or "Standard"
    ref = sp.get("imageReference") or {}
    gen = "V2" if ("gen2" in (ref.get("sku") or "").lower() or sec == "TrustedLaunch") else (vm.get("hyperVGeneration") or "V2")
    f = {
        "vm": vm, "verdict": image_verdict(vm), "location": vm["location"],
        "size": vm["hardwareProfile"]["vmSize"], "zone": (vm.get("zones") or [None])[0],
        "security_type": sec, "hyperv_gen": gen,
        "os_disk": {"id": sp["osDisk"]["managedDisk"]["id"], "name": sp["osDisk"]["name"]},
        "data_disks": [{"id": d["managedDisk"]["id"], "name": d["name"], "lun": d["lun"], "caching": d.get("caching")}
                       for d in sp.get("dataDisks") or []],
        "nics": [], "appgw_ip_pools": [], "subnet_id": None,
    }
    ips = set()
    for ref_nic in vm["networkProfile"]["networkInterfaces"]:
        nic = az.json("network", "nic", "show", "--ids", ref_nic["id"])
        entry = {"id": nic["id"], "name": nic["name"], "rg": _rg_of(nic["id"]), "ipconfigs": [],
                 "primary": bool(ref_nic.get("primary", len(vm["networkProfile"]["networkInterfaces"]) == 1)),
                 "nsg_id": (nic.get("networkSecurityGroup") or {}).get("id"),
                 "accelerated_networking": bool(nic.get("enableAcceleratedNetworking"))}
        for c in nic["ipConfigurations"]:
            entry["ipconfigs"].append({
                "name": c["name"], "private_ip": c["privateIPAddress"],
                "primary": bool(c.get("primary", len(nic["ipConfigurations"]) == 1)),
                "subnet_id": c["subnet"]["id"],
                "allocation": c["privateIPAllocationMethod"],
                "public_ip_id": (c.get("publicIPAddress") or {}).get("id"),
                "lb_pools": _ids(c.get("loadBalancerBackendAddressPools")),
                "nat_rules": _ids(c.get("loadBalancerInboundNatRules")),
                "appgw_pools": _ids(c.get("applicationGatewayBackendAddressPools")),
                "asgs": _ids(c.get("applicationSecurityGroups")),
            })
            ips.add(c["privateIPAddress"])
            f["subnet_id"] = f["subnet_id"] or c["subnet"]["id"]
        f["nics"].append(entry)
    for gw in az.json("network", "application-gateway", "list") or []:
        for pool in gw.get("backendAddressPools") or []:
            for addr in pool.get("backendAddresses") or []:
                if addr.get("ipAddress") in ips:
                    f["appgw_ip_pools"].append({"appgw_id": gw["id"], "pool": pool["name"], "ip": addr["ipAddress"]})
    return f
