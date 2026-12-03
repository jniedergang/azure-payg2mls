"""Retire the source VM once the target is validated: this is what stops the Red Hat meter."""

_POOLS = (("loadBalancerBackendAddressPools", "a load balancer backend pool"),
          ("loadBalancerInboundNatRules", "a load balancer inbound NAT rule"),
          ("applicationGatewayBackendAddressPools", "an Application Gateway backend pool"))


def _check_out_of_service(az, vm, info, service_ip):
    """Live check, whatever the recorded state says: the source must receive no traffic."""
    held = {service_ip} if isinstance(service_ip, str) else set(service_ip or [])
    ips = set()
    for ref in info["networkProfile"]["networkInterfaces"]:
        nic = az.json("network", "nic", "show", "--ids", ref["id"])
        for c in nic["ipConfigurations"]:
            for field, label in _POOLS:
                if c.get(field):
                    raise RuntimeError("%s is still in %s (%s): finish the cutover first" % (vm, label, c[field][0]["id"]))
            if c.get("privateIPAddress") in held:
                raise RuntimeError("%s still holds the service IP %s: finish the cutover first" % (vm, c["privateIPAddress"]))
            ips.add(c.get("privateIPAddress"))
    for gw in az.json("network", "application-gateway", "list") or []:
        for pool in gw.get("backendAddressPools") or []:
            for addr in pool.get("backendAddresses") or []:
                if addr.get("ipAddress") in ips:
                    raise RuntimeError("%s (%s) is still a backend of Application Gateway pool %s/%s"
                                       % (vm, addr["ipAddress"], gw["id"].rsplit("/", 1)[-1], pool["name"]))


def retire(az, rg, vm, confirm, service_ip=None):
    """service_ip: one address or a list (one per IP configuration moved by the cutover)."""
    info = az.json("vm", "show", "-g", rg, "-n", vm)
    if info["storageProfile"].get("dataDisks"):
        raise RuntimeError("%s still has data disks attached: run the cutover first" % vm)
    _check_out_of_service(az, vm, info, service_ip)
    if not confirm("Deallocate %s (stops compute and Red Hat billing)?" % vm):
        return False
    az.write("vm", "deallocate", "-g", rg, "-n", vm)
    if not confirm("DELETE %s, its OS disk and its NIC? This cannot be undone." % vm):
        return False
    az.write("vm", "delete", "-g", rg, "-n", vm, "--yes")
    az.write("disk", "delete", "--ids", info["storageProfile"]["osDisk"]["managedDisk"]["id"], "--yes")
    for nic in info["networkProfile"]["networkInterfaces"]:
        az.write("network", "nic", "delete", "--ids", nic["id"])
    return True
