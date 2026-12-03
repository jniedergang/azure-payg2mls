import unittest
from payg2mls.plan import cutover_steps

def facts(lb=False, pip=False, appgw_ip=False, nat=False, agw_pool=False):
    ipc = {"name": "ipc1", "private_ip": "10.0.0.50", "allocation": "Static",
           "public_ip_id": "/x/pip1" if pip else None,
           "lb_pools": ["/x/lb/be"] if lb else [],
           "nat_rules": ["/x/nat/rule1"] if nat else [],
           "appgw_pools": ["/x/agw/pool/web"] if agw_pool else []}
    return {"vm": {"name": "app1"}, "data_disks": [{"id": "/x/d1", "name": "d1", "lun": 0, "caching": "None"}],
            "nics": [{"id": "/x/nic1", "name": "nic1", "rg": "rg", "ipconfigs": [ipc]}],
            "appgw_ip_pools": [{"appgw_id": "/x/agw", "pool": "web", "ip": "10.0.0.50"}] if appgw_ip else []}

TARGET = {"name": "app1-mls", "nic_id": "/x/nic2", "nic_name": "nic2", "nic_rg": "rg", "ipconfig": "ipc2",
          "private_ip": "10.0.0.41"}


class PlanTest(unittest.TestCase):
    def kinds(self, steps):
        return [s.kind for s in steps]

    def test_mount_steps_carry_the_data_disk_luns(self):
        for path in ("direct-ip", "front-end"):
            s = cutover_steps(facts(lb=path == "front-end"), TARGET, ["httpd"], "10.0.0.40", path)
            for st in s:
                if st.kind in ("mount-start", "stop-unmount") and st.name != "stop-target-services":
                    self.assertEqual(st.args["luns"], [0])
                    self.assertEqual(st.args["services"], ["httpd"])
                if st.undo_kind in ("mount-start", "stop-unmount"):
                    self.assertEqual(st.undo_args["luns"], [0])
                    self.assertEqual(st.undo_args["services"], ["httpd"])

    def test_direct_ip_order(self):
        s = cutover_steps(facts(pip=True), TARGET, ["httpd"], "10.0.0.40", "direct-ip")
        self.assertEqual(self.kinds(s), ["stop-unmount", "detach-disk", "attach-disk", "move-public-ip",
                                         "set-ip", "set-ip", "mount-start", "health"])
        park, svc = [x for x in s if x.kind == "set-ip"]
        self.assertEqual((park.args["vm"], park.args["ip"]), ("app1", "10.0.0.40"))
        self.assertEqual((svc.args["vm"], svc.args["ip"]), ("app1-mls", "10.0.0.50"))
        self.assertEqual(svc.undo_args["ip"], "10.0.0.41")
        self.assertEqual(s[2].args["lun"], 0)

    def test_frontend_order_keeps_ips(self):
        s = cutover_steps(facts(lb=True), TARGET, ["httpd"], "10.0.0.40", "frontend")
        self.assertEqual(self.kinds(s), ["stop-unmount", "pool-add", "stop-unmount", "detach-disk", "attach-disk", "mount-start",
                                         "health", "pool-remove"])
        self.assertNotIn("set-ip", self.kinds(s))
        self.assertEqual(s[1].undo_kind, "pool-remove")
        # services stopped on the target first, so the backend pool sees it down until cutover
        self.assertEqual((s[0].args["vm"], s[0].args["services"], s[0].args["luns"]), ("app1-mls", ["httpd"], []))

    def test_frontend_moves_public_ip_after_health(self):
        s = cutover_steps(facts(pip=True), TARGET, ["httpd"], "10.0.0.40", "frontend")
        kinds = self.kinds(s)
        self.assertEqual(kinds[kinds.index("health") + 1], "move-public-ip")
        mv = [x for x in s if x.kind == "move-public-ip"][0]
        self.assertEqual(mv.args["src"], {"nic_rg": "rg", "nic": "nic1", "ipconfig": "ipc1"})
        self.assertEqual(mv.args["dst"], {"nic_rg": "rg", "nic": "nic2", "ipconfig": "ipc2"})

    def test_frontend_nat_and_appgw_pool_order(self):
        s = cutover_steps(facts(nat=True, agw_pool=True), TARGET, ["httpd"], "10.0.0.40", "frontend")
        self.assertEqual(self.kinds(s), ["stop-unmount", "appgw-pool-add", "stop-unmount", "detach-disk", "attach-disk", "mount-start",
                                         "nat-remove", "nat-add", "health",
                                         "appgw-pool-remove"])
        by_kind = {x.kind: x for x in s}
        self.assertEqual(by_kind["nat-remove"].undo_kind, "nat-add")
        self.assertEqual(by_kind["nat-add"].undo_kind, "nat-remove")
        self.assertEqual(by_kind["appgw-pool-add"].undo_kind, "appgw-pool-remove")
        self.assertEqual(by_kind["appgw-pool-remove"].undo_kind, "appgw-pool-add")

    def test_appgw_by_ip_adds_target_first_and_removes_source_last(self):
        # the target joins the backends before the source stops: the gateway probe marks it
        # healthy as soon as the application starts, without a pool update during the outage
        s = cutover_steps(facts(appgw_ip=True), TARGET, [], "10.0.0.40", "frontend")
        kinds = self.kinds(s)
        self.assertEqual(kinds[1], "appgw-ip-add")
        self.assertEqual(kinds[-1], "appgw-ip-remove")
        add, rem = s[1], s[-1]
        self.assertEqual((add.args["ip"], add.undo_kind, add.undo_args["ip"]), ("10.0.0.41", "appgw-ip-remove", "10.0.0.41"))
        self.assertEqual((rem.args["ip"], rem.undo_kind, rem.undo_args["ip"]), ("10.0.0.50", "appgw-ip-add", "10.0.0.50"))

    def test_names_are_unique(self):
        s = cutover_steps(facts(lb=True, pip=True), TARGET, ["a"], "10.0.0.40", "frontend")
        self.assertEqual(len({x.name for x in s}), len(s))

    def test_names_unique_when_two_load_balancers_share_a_pool_name(self):
        lb = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/loadBalancers/%s/backendAddressPools/be"
        agw = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/applicationGateways/%s"
        f = facts(nat=True)
        ipc = f["nics"][0]["ipconfigs"][0]
        ipc["lb_pools"] = [lb % "lb1", lb % "lb2"]
        ipc["nat_rules"] = [(lb % "lb1").replace("backendAddressPools/be", "inboundNatRules/ssh"),
                            (lb % "lb2").replace("backendAddressPools/be", "inboundNatRules/ssh")]
        ipc["appgw_pools"] = [agw % "g1" + "/backendAddressPools/web", agw % "g2" + "/backendAddressPools/web"]
        f["appgw_ip_pools"] = [{"appgw_id": agw % "g1", "pool": "web", "ip": "10.0.0.50"},
                               {"appgw_id": agw % "g2", "pool": "web", "ip": "10.0.0.50"}]
        s = cutover_steps(f, TARGET, ["a"], "10.0.0.40", "frontend")
        names = [x.name for x in s]
        self.assertEqual(len(set(names)), len(names), names)
        self.assertIn("lb-add:lb1/be", names)
        self.assertIn("nat-move:lb2/ssh", names)
        self.assertIn("agw-ip-add:g1/web", names)


if __name__ == "__main__":
    unittest.main()


def facts_multi():
    def ipc(name, ip, primary, **kw):
        d = {"name": name, "private_ip": ip, "allocation": "Static", "primary": primary, "subnet_id": "/x/snet",
             "public_ip_id": None, "lb_pools": [], "nat_rules": [], "appgw_pools": []}
        d.update(kw)
        return d
    return {"vm": {"name": "app1"}, "data_disks": [{"id": "/x/d1", "name": "d1", "lun": 0, "caching": "None"}],
            "nics": [{"id": "/x/nicb", "name": "nicb", "rg": "rg", "primary": False,
                      "ipconfigs": [ipc("ipc3", "10.0.1.50", True, public_ip_id="/x/pip3")]},
                     {"id": "/x/nica", "name": "nica", "rg": "rg", "primary": True,
                      "ipconfigs": [ipc("ipc2", "10.0.0.51", False, lb_pools=["/x/lb2/backendAddressPools/be"]),
                                    ipc("ipc1", "10.0.0.50", True, lb_pools=["/x/lb/backendAddressPools/be"])]}],
            "appgw_ip_pools": [{"appgw_id": "/x/agw", "pool": "web", "ip": "10.0.0.51"}]}


TARGET_MULTI = {"name": "app1-mls", "nic_id": "/x/t1", "nic_name": "t1", "nic_rg": "rg", "ipconfig": "tp", "private_ip": "10.0.0.41",
                "pairs": [{"src_nic": "nica", "src_ipconfig": "ipc1", "nic_rg": "rg", "nic": "t1", "ipconfig": "tp", "private_ip": "10.0.0.41"},
                          {"src_nic": "nica", "src_ipconfig": "ipc2", "nic_rg": "rg", "nic": "t1", "ipconfig": "ipc2", "private_ip": "10.0.0.42"},
                          {"src_nic": "nicb", "src_ipconfig": "ipc3", "nic_rg": "rg", "nic": "t2", "ipconfig": "ipc3", "private_ip": "10.0.1.42"}]}


def by_kind(steps, name):
    return next(x for x in steps if x.name == name)


class MultiPlanTest(unittest.TestCase):
    def test_one_nic_with_two_ip_configurations_needs_no_deallocation(self):
        f = facts_multi()
        f["nics"] = [n for n in f["nics"] if n["name"] == "nica"]
        t = dict(TARGET_MULTI, pairs=TARGET_MULTI["pairs"][:2])
        names = [x.name for x in cutover_steps(f, t, ["httpd"], "10.0.0.40,10.0.0.39", "direct-ip")]
        self.assertNotIn("deallocate-source", names)
        self.assertNotIn("start-target-vm", names)

    def test_direct_ip_moves_every_ip_configuration(self):
        s = cutover_steps(facts_multi(), TARGET_MULTI, ["httpd"], "10.0.0.40,10.0.0.39,10.0.1.40", "direct-ip")
        names = [x.name for x in s]
        # nicb is a secondary NIC: Azure refuses to change its address while the VM runs
        self.assertEqual(names, ["stop-source", "detach:d1", "attach:d1", "public-ip:nicb/ipc3",
                                 "deallocate-source", "deallocate-target",
                                 "ip-park-source:nica/ipc1", "ip-park-source:nica/ipc2", "ip-park-source:nicb/ipc3",
                                 "ip-service-target:nica/ipc1", "ip-service-target:nica/ipc2", "ip-service-target:nicb/ipc3",
                                 "start-target-vm", "start-target", "health"])
        self.assertEqual((by_kind(s, "deallocate-source").kind, by_kind(s, "deallocate-source").undo_kind), ("vm-deallocate", "vm-start"))
        self.assertEqual(by_kind(s, "start-target-vm").args, {"vm": "app1-mls"})
        by = {x.name: x for x in s}
        self.assertEqual((by["ip-park-source:nica/ipc2"].args["ipconfig"], by["ip-park-source:nica/ipc2"].args["ip"]), ("ipc2", "10.0.0.39"))
        svc = by["ip-service-target:nicb/ipc3"]
        self.assertEqual((svc.args["nic"], svc.args["ipconfig"], svc.args["ip"], svc.undo_args["ip"]), ("t2", "ipc3", "10.0.1.50", "10.0.1.42"))
        pip = by["public-ip:nicb/ipc3"]
        self.assertEqual((pip.args["src"]["nic"], pip.args["dst"]["nic"]), ("nicb", "t2"))

    def test_direct_ip_needs_one_parking_ip_per_configuration(self):
        with self.assertRaises(ValueError):
            cutover_steps(facts_multi(), TARGET_MULTI, ["httpd"], "10.0.0.40", "direct-ip")

    def test_frontend_maps_each_membership_to_its_target_configuration(self):
        s = cutover_steps(facts_multi(), TARGET_MULTI, ["httpd"], None, "frontend")
        by = {x.name: x for x in s}
        self.assertEqual(len(by), len(s))  # unique names
        add1, add2 = by["lb-add:lb/be:nica/ipc1"], by["lb-add:lb2/be:nica/ipc2"]
        self.assertEqual((add1.args["nic"], add1.args["ipconfig"]), ("t1", "tp"))
        self.assertEqual((add2.args["nic"], add2.args["ipconfig"]), ("t1", "ipc2"))
        self.assertEqual(by["lb-remove:lb2/be:nica/ipc2"].args["ipconfig"], "ipc2")
        agw = by["agw-ip-add:agw/web"]
        self.assertEqual(agw.args["ip"], "10.0.0.42")  # the target IP paired with the source 10.0.0.51
        self.assertEqual(by["agw-ip-remove:agw/web"].args["ip"], "10.0.0.51")
        self.assertIn("public-ip:nicb/ipc3", by)
        self.assertNotIn("set-ip", [x.kind for x in s])
