import unittest
from payg2mls import facts
from payg2mls.azure import Az
from tests.fakes import FakeRunner, ok

RHEL_VM = {
    "id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/app1",
    "name": "app1", "location": "francecentral", "zones": ["1"],
    "hardwareProfile": {"vmSize": "Standard_D2s_v5"},
    "securityProfile": None, "licenseType": None, "plan": None,
    "storageProfile": {
        "imageReference": {"publisher": "RedHat", "offer": "RHEL", "sku": "9-lvm-gen2", "exactVersion": "9.9.1"},
        "osDisk": {"name": "app1-os", "managedDisk": {"id": "/x/disks/app1-os"}},
        "dataDisks": [{"name": "app1-data", "lun": 0, "caching": "ReadOnly", "managedDisk": {"id": "/x/disks/app1-data"}}],
    },
    "networkProfile": {"networkInterfaces": [{"id": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/app1-nic"}]},
}
NIC = {
    "id": RHEL_VM["networkProfile"]["networkInterfaces"][0]["id"], "name": "app1-nic",
    "networkSecurityGroup": {"id": "/x/networkSecurityGroups/app-nsg"}, "enableAcceleratedNetworking": True,
    "ipConfigurations": [{
        "applicationSecurityGroups": [{"id": "/x/applicationSecurityGroups/web"}],
        "name": "ipconfig1", "privateIPAddress": "10.0.0.50", "privateIPAllocationMethod": "Static",
        "subnet": {"id": "/x/subnets/s1"},
        "publicIPAddress": {"id": "/x/publicIPAddresses/pip1"},
        "loadBalancerBackendAddressPools": [{"id": "/x/loadBalancers/lb1/backendAddressPools/be"}],
        "loadBalancerInboundNatRules": None,
        "applicationGatewayBackendAddressPools": None,
    }],
}
APPGWS = [{"id": "/x/applicationGateways/agw1", "backendAddressPools": [
    {"name": "web", "backendAddresses": [{"ipAddress": "10.0.0.50"}, {"ipAddress": "10.0.0.9"}]},
    {"name": "other", "backendAddresses": [{"fqdn": "a.example"}]}]}]


class VerdictTest(unittest.TestCase):
    def test_rhel_payg(self):
        self.assertEqual(facts.image_verdict(RHEL_VM), "rhel-payg")

    def test_rhel_byos_license(self):
        self.assertEqual(facts.image_verdict(dict(RHEL_VM, licenseType="RHEL_BYOS")), "rhel-byos")

    def test_custom_image(self):
        vm = {"storageProfile": {"imageReference": {"id": "/x/images/img"}}}
        self.assertEqual(facts.image_verdict(vm), "custom")
        self.assertEqual(facts.image_verdict({"storageProfile": {"imageReference": None}}), "custom")

    def test_other_publisher(self):
        vm = {"storageProfile": {"imageReference": {"publisher": "susellc", "offer": "suse-mls-9-byos"}}}
        self.assertEqual(facts.image_verdict(vm), "other")

    def test_mls_offer(self):
        self.assertEqual(facts.mls_offer(9), "suse-mls-9-byos")
        with self.assertRaises(ValueError):
            facts.mls_offer(7)


class CollectTest(unittest.TestCase):
    def test_collect(self):
        r = FakeRunner([ok("vm show", RHEL_VM), ok("network nic show", NIC),
                        ok("application-gateway list", APPGWS)])
        f = facts.collect(Az(runner=r), "rg", "app1")
        self.assertEqual(f["verdict"], "rhel-payg")
        self.assertEqual(f["zone"], "1")
        self.assertEqual(f["security_type"], "Standard")
        self.assertEqual(f["hyperv_gen"], "V2")
        self.assertEqual(f["data_disks"], [{"id": "/x/disks/app1-data", "name": "app1-data", "lun": 0, "caching": "ReadOnly"}])
        ipc = f["nics"][0]["ipconfigs"][0]
        self.assertEqual(ipc["private_ip"], "10.0.0.50")
        self.assertEqual(ipc["lb_pools"], ["/x/loadBalancers/lb1/backendAddressPools/be"])
        self.assertEqual(ipc["nat_rules"], [])
        self.assertEqual(f["nics"][0]["rg"], "rg")
        self.assertEqual(f["appgw_ip_pools"], [{"appgw_id": "/x/applicationGateways/agw1", "pool": "web", "ip": "10.0.0.50"}])
        self.assertEqual(f["subnet_id"], "/x/subnets/s1")
        self.assertEqual(f["nics"][0]["nsg_id"], "/x/networkSecurityGroups/app-nsg")
        self.assertTrue(f["nics"][0]["accelerated_networking"])
        self.assertEqual(ipc["asgs"], ["/x/applicationSecurityGroups/web"])

    def test_latest_urn(self):
        r = FakeRunner([ok("vm image list", [{"urn": "susellc:suse-mls-9-byos:gen2:2026.08.20", "version": "2026.08.20"},
                                             {"urn": "susellc:suse-mls-9-byos:gen2:2026.11.10", "version": "2026.11.10"}])])
        self.assertEqual(facts.latest_mls_urn(Az(runner=r), "francecentral", 9), "susellc:suse-mls-9-byos:gen2:2026.11.10")
        self.assertIn("--all", r.calls[0])


if __name__ == "__main__":
    unittest.main()


class LayoutTest(unittest.TestCase):
    def test_nics_follow_the_vm_list_order_ip_configurations_their_name(self):
        from payg2mls.facts import layout
        ipc = lambda n, p: {"name": n, "primary": p}
        nics = [{"name": "nic-z", "primary": False, "ipconfigs": [ipc("b", False), ipc("a", True)]},
                {"name": "nic-p", "primary": True, "ipconfigs": [ipc("y", False), ipc("p", True), ipc("x", False)]},
                {"name": "nic-a", "primary": False, "ipconfigs": [ipc("c", True)]}]
        self.assertEqual([(n["name"], c["name"]) for n, c in layout(nics)],
                         [("nic-p", "p"), ("nic-p", "x"), ("nic-p", "y"), ("nic-z", "a"), ("nic-z", "b"), ("nic-a", "c")])
