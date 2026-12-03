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
