import unittest
from payg2mls.assess import evaluate

def facts(**kw):
    f = {"verdict": "rhel-payg", "security_type": "Standard", "data_disks": [{"name": "d", "lun": 0}],
         "nics": [{"name": "n", "ipconfigs": [{"name": "ipc", "private_ip": "10.0.0.50", "allocation": "Static",
                                               "public_ip_id": None, "lb_pools": [], "nat_rules": [], "appgw_pools": []}]}],
         "appgw_ip_pools": [], "size": "Standard_D2s_v5", "zone": None, "location": "francecentral"}
    f.update(kw)
    return f

INV = {"version": "9.6", "pacemaker": False, "app-dirs": ["4096\t/opt/x"]}


class EvaluateTest(unittest.TestCase):
    def test_direct_ip_rhel_payg(self):
        a = evaluate(facts(), INV)
        self.assertEqual((a["el_major"], a["mls_offer"], a["path"]), (9, "suse-mls-9-byos", "direct-ip"))
        self.assertEqual(a["blockers"], [])
        self.assertEqual(a["estimate_s"], 60 + 120)

    def test_frontend_path_when_lb_pool(self):
        f = facts()
        f["nics"][0]["ipconfigs"][0]["lb_pools"] = ["/x/lb/be"]
        a = evaluate(f, INV)
        self.assertEqual(a["path"], "frontend")
        self.assertEqual(a["estimate_s"], 60 + 120)  # data disks still move while the app is stopped

    def test_frontend_without_data_disk_is_a_pool_switch(self):
        f = facts(data_disks=[])
        f["nics"][0]["ipconfigs"][0]["lb_pools"] = ["/x/lb/be"]
        self.assertEqual(evaluate(f, INV)["estimate_s"], 60 + 30)

    def test_frontend_path_when_appgw_ip_pool(self):
        self.assertEqual(evaluate(facts(appgw_ip_pools=[{"appgw_id": "g", "pool": "p", "ip": "10.0.0.50"}]), INV)["path"], "frontend")

    def test_pacemaker_blocks(self):
        a = evaluate(facts(), dict(INV, pacemaker=True))
        self.assertTrue(any("Pacemaker" in b for b in a["blockers"]))

    def test_unsupported_el_blocks(self):
        a = evaluate(facts(), dict(INV, version="7.9"))
        self.assertIsNone(a["mls_offer"])
        self.assertTrue(any("EL7" in b for b in a["blockers"]))

    def test_unknown_el_version_has_a_clear_blocker(self):
        a = evaluate(facts(), dict(INV, version=""))
        self.assertTrue(a["blockers"])
        self.assertFalse(any("None" in b for b in a["blockers"]))
        self.assertTrue(any("could not be determined" in b for b in a["blockers"]))

    def test_data_on_os_disk_blocks(self):
        a = evaluate(facts(), dict(INV, **{"app-dirs": ["5368709120\t/opt/app"]}))
        self.assertTrue(any("/opt/app" in b for b in a["blockers"]))

    def test_not_rhel_payg_warns(self):
        a = evaluate(facts(verdict="custom"), INV)
        self.assertTrue(any("no Red Hat software meter" in w for w in a["warnings"]))
        self.assertEqual(a["blockers"], [])

    def test_dynamic_ip_warns(self):
        f = facts()
        f["nics"][0]["ipconfigs"][0]["allocation"] = "Dynamic"
        self.assertTrue(any("Dynamic" in w for w in evaluate(f, INV)["warnings"]))

    def test_several_nics_and_ip_configurations_are_supported_with_a_guest_warning(self):
        f = facts()
        f["nics"][0]["ipconfigs"].append(dict(f["nics"][0]["ipconfigs"][0], name="ipc2", private_ip="10.0.0.51"))
        f["nics"].append(dict(f["nics"][0], name="n2", ipconfigs=[dict(f["nics"][0]["ipconfigs"][0], name="ipc3")]))
        a = evaluate(f, INV)
        self.assertEqual(a["blockers"], [])
        self.assertTrue(any("3 IP configurations" in w and "guest" in w for w in a["warnings"]))
        self.assertEqual(a["estimate_s"], 60 + 120 + 2 * 15 + 120)  # two NICs: both VMs deallocated
        self.assertEqual((a["summary"]["nics"], a["summary"]["ip_configurations"]), (2, 3))

    def test_frontend_warns_about_ip_configurations_outside_the_pools(self):
        f = facts()
        f["nics"][0]["ipconfigs"][0]["lb_pools"] = ["/x/lb/be"]
        f["nics"][0]["ipconfigs"].append(dict(f["nics"][0]["ipconfigs"][0], name="ipc2", lb_pools=[]))
        a = evaluate(f, INV)
        self.assertTrue(any("n/ipc2" in w and "front end" in w for w in a["warnings"]))
        self.assertEqual(a["estimate_s"], 60 + 120)

    def test_reports_nsg_asgs_and_accelerated_networking(self):
        f = facts()
        f["nics"][0].update(nsg_id="/x/networkSecurityGroups/app-nsg", accelerated_networking=True)
        f["nics"][0]["ipconfigs"][0]["asgs"] = ["/x/applicationSecurityGroups/web"]
        s = evaluate(f, INV)["summary"]
        self.assertEqual(s["nsg"], "/x/networkSecurityGroups/app-nsg")
        self.assertEqual(s["asgs"], ["/x/applicationSecurityGroups/web"])
        self.assertTrue(s["accelerated_networking"])


if __name__ == "__main__":
    unittest.main()
