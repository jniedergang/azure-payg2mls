"""Ordered, data-only cutover steps. Each step names its own undo."""
from dataclasses import dataclass, field


@dataclass
class Step:
    name: str
    kind: str
    args: dict
    undo_kind: str = None
    undo_args: dict = field(default_factory=dict)


def _label(rid):
    """'<lb or gateway>/<pool or rule>' from a sub-resource ID: pool names are only unique per parent."""
    p = rid.rstrip("/").split("/")
    return "%s/%s" % (p[-3], p[-1]) if len(p) >= 3 else rid


def cutover_steps(f, target, services, park_ip, path):
    src = f["vm"]["name"]
    tgt = target["name"]
    ipc = f["nics"][0]["ipconfigs"][0]
    nic = f["nics"][0]
    svc_ip = ipc["private_ip"]
    luns = [d["lun"] for d in f["data_disks"]]
    on_src = {"vm": src, "services": services, "luns": luns}
    on_tgt = {"vm": tgt, "services": services, "luns": luns}
    s = [Step("stop-source", "stop-unmount", on_src, "mount-start", on_src)]
    for d in f["data_disks"]:
        s.append(Step("detach:%s" % d["name"], "detach-disk", {"vm": src, "disk": d["name"]},
                      "attach-disk", {"vm": src, "disk_id": d["id"], "lun": d["lun"], "caching": d["caching"]}))
        s.append(Step("attach:%s" % d["name"], "attach-disk", {"vm": tgt, "disk_id": d["id"], "lun": d["lun"], "caching": d["caching"]},
                      "detach-disk", {"vm": tgt, "disk": d["name"]}))
    tnic = {"nic_rg": target["nic_rg"], "nic": target["nic_name"], "ipconfig": target["ipconfig"]}
    snic = {"nic_rg": nic["rg"], "nic": nic["name"], "ipconfig": ipc["name"]}
    if path == "direct-ip":
        if ipc["public_ip_id"]:
            s.append(Step("public-ip", "move-public-ip", {"pip_id": ipc["public_ip_id"], "src": snic, "dst": tnic},
                          "move-public-ip", {"pip_id": ipc["public_ip_id"], "src": tnic, "dst": snic}))
        s.append(Step("ip-park-source", "set-ip", dict(snic, vm=src, ip=park_ip), "set-ip", dict(snic, vm=src, ip=svc_ip)))
        s.append(Step("ip-service-target", "set-ip", dict(tnic, vm=tgt, ip=svc_ip),
                      "set-ip", dict(tnic, vm=tgt, ip=target["private_ip"])))
        s += [Step("start-target", "mount-start", on_tgt, "stop-unmount", on_tgt),
              Step("health", "health", {"vm": tgt})]
        return s
    # The target joins the backends before the source stops: the probe marks it healthy as
    # soon as its application starts, so no pool update happens during the outage.
    early, removals = [], []
    for pool in ipc["lb_pools"]:
        early.append(Step("lb-add:%s" % _label(pool), "pool-add", dict(tnic, pool_id=pool), "pool-remove", dict(tnic, pool_id=pool)))
        removals.append(Step("lb-remove:%s" % _label(pool), "pool-remove", dict(snic, pool_id=pool), "pool-add", dict(snic, pool_id=pool)))
    for pool in ipc["appgw_pools"]:
        early.append(Step("agw-add:%s" % _label(pool), "appgw-pool-add", dict(tnic, pool_id=pool), "appgw-pool-remove", dict(tnic, pool_id=pool)))
        removals.append(Step("agw-remove:%s" % _label(pool), "appgw-pool-remove", dict(snic, pool_id=pool), "appgw-pool-add", dict(snic, pool_id=pool)))
    for p in f["appgw_ip_pools"]:
        label = "%s/%s" % (p["appgw_id"].rstrip("/").rsplit("/", 1)[-1], p["pool"])
        tgt_ip = {"appgw_id": p["appgw_id"], "pool": p["pool"], "ip": target["private_ip"]}
        src_ip = {"appgw_id": p["appgw_id"], "pool": p["pool"], "ip": svc_ip}
        early.append(Step("agw-ip-add:%s" % label, "appgw-ip-add", tgt_ip, "appgw-ip-remove", tgt_ip))
        removals.append(Step("agw-ip-remove:%s" % label, "appgw-ip-remove", src_ip, "appgw-ip-add", src_ip))
    quiet = Step("stop-target-services", "stop-unmount", {"vm": tgt, "services": services, "luns": []})
    s = [quiet] + early + s
    s += [Step("start-target", "mount-start", on_tgt, "stop-unmount", on_tgt)]
    for rule in ipc["nat_rules"]:
        s.append(Step("nat-move:%s" % _label(rule), "nat-remove", dict(snic, rule_id=rule), "nat-add", dict(snic, rule_id=rule)))
        s.append(Step("nat-add:%s" % _label(rule), "nat-add", dict(tnic, rule_id=rule), "nat-remove", dict(tnic, rule_id=rule)))
    s.append(Step("health", "health", {"vm": tgt}))
    if ipc["public_ip_id"]:
        s.append(Step("public-ip", "move-public-ip", {"pip_id": ipc["public_ip_id"], "src": snic, "dst": tnic},
                      "move-public-ip", {"pip_id": ipc["public_ip_id"], "src": tnic, "dst": snic}))
    return s + removals
