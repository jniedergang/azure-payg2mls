import unittest
from payg2mls.azure import Az
from payg2mls.retire import retire
from tests.fakes import FakeRunner, ok

VM = {"storageProfile": {"osDisk": {"managedDisk": {"id": "/x/disks/os1"}}, "dataDisks": []},
      "networkProfile": {"networkInterfaces": [{"id": "/x/nics/nic1"}]}}


def nic(ip="10.0.0.40", **fields):
    return {"ipConfigurations": [dict({"name": "c", "privateIPAddress": ip}, **fields)]}


def live(n=None, gws=None):
    return [ok("vm show", VM), ok("nic show", n or nic()), ok("application-gateway list", gws or [])]


class RetireTest(unittest.TestCase):
    def test_two_confirmations(self):
        r = FakeRunner(live() + [ok("vm deallocate", {}), ok("vm delete", {}), ok("disk delete", {}), ok("nic delete", {})])
        self.assertTrue(retire(Az(runner=r), "rg", "app1", confirm=lambda m: True, service_ip="10.0.0.50"))
        kinds = [" ".join(c[1:3]) for c in r.calls]
        self.assertEqual(kinds, ["vm show", "network nic", "network application-gateway", "vm deallocate", "vm delete",
                                 "disk delete", "network nic"])

    def test_refuses_with_data_disks_attached(self):
        vm = dict(VM, storageProfile=dict(VM["storageProfile"], dataDisks=[{"name": "d"}]))
        r = FakeRunner([ok("vm show", vm)])
        with self.assertRaises(RuntimeError):
            retire(Az(runner=r), "rg", "app1", confirm=lambda m: True)

    def test_second_refusal_keeps_vm(self):
        answers = iter([True, False])
        r = FakeRunner(live() + [ok("vm deallocate", {})])
        self.assertFalse(retire(Az(runner=r), "rg", "app1", confirm=lambda m: next(answers)))

    def test_refuses_while_still_in_a_pool_or_holding_the_service_ip(self):
        cases = [nic(loadBalancerBackendAddressPools=[{"id": "/x/lb/be"}]),
                 nic(loadBalancerInboundNatRules=[{"id": "/x/lb/nat"}]),
                 nic(applicationGatewayBackendAddressPools=[{"id": "/x/agw/web"}]),
                 nic("10.0.0.50")]
        for n in cases:
            r = FakeRunner(live(n))
            with self.assertRaises(RuntimeError):
                retire(Az(runner=r), "rg", "app1", confirm=lambda m: True, service_ip="10.0.0.50")
            self.assertFalse([c for c in r.calls if "deallocate" in c])

    def test_refuses_while_holding_any_of_several_service_ips(self):
        r = FakeRunner(live(nic("10.0.0.51")))
        with self.assertRaisesRegex(RuntimeError, "10.0.0.51"):
            retire(Az(runner=r), "rg", "app1", confirm=lambda m: True, service_ip=["10.0.0.50", "10.0.0.51"])

    def test_refuses_while_its_ip_is_an_application_gateway_backend(self):
        gws = [{"id": "/x/agw", "backendAddressPools": [{"name": "web", "backendAddresses": [{"ipAddress": "10.0.0.40"}]}]}]
        r = FakeRunner(live(gws=gws))
        with self.assertRaises(RuntimeError):
            retire(Az(runner=r), "rg", "app1", confirm=lambda m: True)


if __name__ == "__main__":
    unittest.main()
