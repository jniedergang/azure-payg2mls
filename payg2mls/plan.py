"""Ordered, data-only cutover steps. Each step names its own undo."""
from dataclasses import dataclass, field

from payg2mls.facts import layout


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


def pairs(f, target):
    """Source and target IP configurations, matched in canonical layout order.

    Each pair is (source nic, source ipconfig, source ref, target ref, target private IP).
    A target saved before multi-NIC support carries a single nic/ipconfig: it pairs with the
    source primary IP configuration.
    """
    src = layout(f["nics"])
    tps = target.get("pairs") or [{"nic_rg": target["nic_rg"], "nic": target["nic_name"],
                                   "ipconfig": target["ipconfig"], "private_ip": target["private_ip"]}]
    if len(tps) != len(src) and target.get("pairs"):
        raise ValueError("the target has %d IP configurations, the source %d" % (len(tps), len(src)))
    out = []
    for (nic, ipc), t in zip(src, tps):
        out.append((nic, ipc, {"nic_rg": nic["rg"], "nic": nic["name"], "ipconfig": ipc["name"]},
                    {"nic_rg": t["nic_rg"], "nic": t["nic"], "ipconfig": t["ipconfig"]}, t["private_ip"]))
    return out


def cutover_steps(f, target, services, park_ip, path):
    src = f["vm"]["name"]
    tgt = target["name"]
    pr = pairs(f, target)
    multi = len(pr) > 1
    sfx = (lambda nic, ipc: ":%s/%s" % (nic["name"], ipc["name"])) if multi else (lambda nic, ipc: "")
    luns = [d["lun"] for d in f["data_disks"]]
    on_src = {"vm": src, "services": services, "luns": luns}
    on_tgt = {"vm": tgt, "services": services, "luns": luns}
    s = [Step("stop-source", "stop-unmount", on_src, "mount-start", on_src)]
    for d in f["data_disks"]:
        s.append(Step("detach:%s" % d["name"], "detach-disk", {"vm": src, "disk": d["name"]},
                      "attach-disk", {"vm": src, "disk_id": d["id"], "lun": d["lun"], "caching": d["caching"]}))
        s.append(Step("attach:%s" % d["name"], "attach-disk", {"vm": tgt, "disk_id": d["id"], "lun": d["lun"], "caching": d["caching"]},
                      "detach-disk", {"vm": tgt, "disk": d["name"]}))

    def pip_step(nic, ipc, snic, tnic):
        return Step("public-ip" + sfx(nic, ipc), "move-public-ip", {"pip_id": ipc["public_ip_id"], "src": snic, "dst": tnic},
                    "move-public-ip", {"pip_id": ipc["public_ip_id"], "src": tnic, "dst": snic})

    if path == "direct-ip":
        parks = [x.strip() for x in (park_ip or "").split(",") if x.strip()]
        if len(parks) != len(pr):
            raise ValueError("direct-ip needs one parking IP per IP configuration: %d given, %d needed" % (len(parks), len(pr)))
        s += [pip_step(nic, ipc, snic, tnic) for nic, ipc, snic, tnic, _ in pr if ipc["public_ip_id"]]
        # Azure refuses to change the address of a secondary NIC of a running VM: both VMs are
        # deallocated around the address changes (the source is already out of service)
        secondary = len(f["nics"]) > 1
        if secondary:
            s += [Step("deallocate-source", "vm-deallocate", {"vm": src}, "vm-start", {"vm": src}),
                  Step("deallocate-target", "vm-deallocate", {"vm": tgt}, "vm-start", {"vm": tgt})]
        for (nic, ipc, snic, _, _), park in zip(pr, parks):
            s.append(Step("ip-park-source" + sfx(nic, ipc), "set-ip", dict(snic, vm=src, ip=park),
                          "set-ip", dict(snic, vm=src, ip=ipc["private_ip"])))
        for nic, ipc, _, tnic, tip in pr:
            s.append(Step("ip-service-target" + sfx(nic, ipc), "set-ip", dict(tnic, vm=tgt, ip=ipc["private_ip"]),
                          "set-ip", dict(tnic, vm=tgt, ip=tip)))
        if secondary:
            s.append(Step("start-target-vm", "vm-start", {"vm": tgt}, "vm-deallocate", {"vm": tgt}))
        s += [Step("start-target", "mount-start", on_tgt, "stop-unmount", on_tgt),
              Step("health", "health", {"vm": tgt})]
        return s
    # The target joins the backends before the source stops: the probe marks it healthy as
    # soon as its application starts, so no pool update happens during the outage.
    early, removals, nat, pips = [], [], [], []
    for nic, ipc, snic, tnic, _ in pr:
        x = sfx(nic, ipc)
        for pool in ipc["lb_pools"]:
            early.append(Step("lb-add:%s%s" % (_label(pool), x), "pool-add", dict(tnic, pool_id=pool), "pool-remove", dict(tnic, pool_id=pool)))
            removals.append(Step("lb-remove:%s%s" % (_label(pool), x), "pool-remove", dict(snic, pool_id=pool), "pool-add", dict(snic, pool_id=pool)))
        for pool in ipc["appgw_pools"]:
            early.append(Step("agw-add:%s%s" % (_label(pool), x), "appgw-pool-add", dict(tnic, pool_id=pool), "appgw-pool-remove", dict(tnic, pool_id=pool)))
            removals.append(Step("agw-remove:%s%s" % (_label(pool), x), "appgw-pool-remove", dict(snic, pool_id=pool), "appgw-pool-add", dict(snic, pool_id=pool)))
        for rule in ipc["nat_rules"]:
            nat.append(Step("nat-move:%s%s" % (_label(rule), x), "nat-remove", dict(snic, rule_id=rule), "nat-add", dict(snic, rule_id=rule)))
            nat.append(Step("nat-add:%s%s" % (_label(rule), x), "nat-add", dict(tnic, rule_id=rule), "nat-remove", dict(tnic, rule_id=rule)))
        if ipc["public_ip_id"]:
            pips.append(pip_step(nic, ipc, snic, tnic))
    by_ip = {ipc["private_ip"]: (nic, ipc, tip) for nic, ipc, _, _, tip in pr}
    labels = ["%s/%s" % (p["appgw_id"].rstrip("/").rsplit("/", 1)[-1], p["pool"]) for p in f["appgw_ip_pools"]]
    for p, label in zip(f["appgw_ip_pools"], labels):
        # An address that belongs to no IP configuration of the VM is not ours to move.
        nic, ipc, tip = by_ip.get(p.get("ip"), (None, None, None)) if multi else (pr[0][0], pr[0][1], pr[0][4])
        if ipc is None:
            continue
        if labels.count(label) > 1:
            label += sfx(nic, ipc)
        tgt_ip = {"appgw_id": p["appgw_id"], "pool": p["pool"], "ip": tip}
        src_ip = {"appgw_id": p["appgw_id"], "pool": p["pool"], "ip": ipc["private_ip"]}
        early.append(Step("agw-ip-add:%s" % label, "appgw-ip-add", tgt_ip, "appgw-ip-remove", tgt_ip))
        removals.append(Step("agw-ip-remove:%s" % label, "appgw-ip-remove", src_ip, "appgw-ip-add", src_ip))
    quiet = Step("stop-target-services", "stop-unmount", {"vm": tgt, "services": services, "luns": []})
    s = [quiet] + early + s
    s += [Step("start-target", "mount-start", on_tgt, "stop-unmount", on_tgt)]
    s += nat
    s.append(Step("health", "health", {"vm": tgt}))
    return s + pips + removals
