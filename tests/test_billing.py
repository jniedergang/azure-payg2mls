import unittest
from payg2mls import billing
from payg2mls.azure import Az
from tests.fakes import FakeRunner, ok

ROWS = {"properties": {"columns": [{"name": "Cost"}, {"name": "UsageDate"}, {"name": "ResourceId"},
                                   {"name": "MeterCategory"}, {"name": "MeterSubCategory"}, {"name": "Meter"}],
                       "rows": [[1.2, 20261203, "/x/virtualmachines/app1", "Virtual Machines", "Dsv5 Series", "D2s v5"],
                                [0.6, 20261203, "/x/virtualmachines/app1", "Virtual Machines Licenses", "Red Hat Enterprise Linux", "1-4 vCPU VM License"],
                                [1.2, 20261203, "/x/virtualmachines/app1-mls", "Virtual Machines", "Dsv5 Series", "D2s v5"]]}}


class BillingTest(unittest.TestCase):
    def test_query_and_verdict(self):
        r = FakeRunner([ok("CostManagement/query", ROWS)])
        rows = billing.query(Az(runner=r), "s", "rg", "2026-12-02")
        self.assertEqual(rows[1]["meter_subcategory"], "Red Hat Enterprise Linux")
        self.assertEqual(rows[0]["date"], "2026-12-03")
        v = billing.verdict(rows, "app1")
        self.assertTrue(v["billed"])
        self.assertAlmostEqual(v["red_hat_cost"], 0.6)
        self.assertFalse(billing.verdict(rows, "app1-mls")["billed"])

    def test_follows_next_link(self):
        import copy
        import json
        page1 = copy.deepcopy(ROWS)
        page1["properties"]["rows"] = ROWS["properties"]["rows"][:1]
        page1["properties"]["nextLink"] = "https://management.azure.com/next?skiptoken=abc"
        page2 = copy.deepcopy(ROWS)
        page2["properties"]["rows"] = ROWS["properties"]["rows"][1:]
        page2["properties"]["nextLink"] = None
        r = FakeRunner([ok("skiptoken=abc", page2), ok("CostManagement/query", page1)])
        rows = billing.query(Az(runner=r), "s", "rg", "2026-12-02")
        self.assertEqual(len(rows), 3)
        self.assertTrue(billing.verdict(rows, "app1")["billed"])
        # the same query body is posted to the next link
        bodies = [json.loads(c[c.index("--body") + 1]) for c in r.calls]
        self.assertEqual(bodies[0], bodies[1])


if __name__ == "__main__":
    unittest.main()
