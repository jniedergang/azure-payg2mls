"""Cost Management query: is a Red Hat software meter still billed for the VM?"""
import json
import time

RED_HAT = ("red hat", "rhel")


def query(az, subscription, rg, since):
    today = time.strftime("%Y-%m-%d", time.gmtime())
    body = {"type": "ActualCost", "timeframe": "Custom",
            "timePeriod": {"from": since + "T00:00:00Z", "to": today + "T23:59:59Z"},
            "dataset": {"granularity": "Daily", "aggregation": {"c": {"name": "Cost", "function": "Sum"}},
                        "grouping": [{"type": "Dimension", "name": n} for n in
                                     ("ResourceId", "MeterCategory", "MeterSubCategory", "Meter")]}}
    url = ("https://management.azure.com/subscriptions/%s/resourceGroups/%s/providers/"
           "Microsoft.CostManagement/query?api-version=2023-11-01" % (subscription, rg))
    rows = []
    while url:  # a resource group with many resources spans several pages
        data = az.json("rest", "--method", "post", "--url", url, "--body", json.dumps(body))
        cols = [c["name"] for c in data["properties"]["columns"]]
        for r in data["properties"]["rows"]:
            d = dict(zip(cols, r))
            day = str(d["UsageDate"])
            rows.append({"date": "%s-%s-%s" % (day[:4], day[4:6], day[6:8]), "resource": d["ResourceId"],
                         "meter_category": d["MeterCategory"], "meter_subcategory": d["MeterSubCategory"],
                         "meter": d["Meter"], "cost": d["Cost"]})
        url = data["properties"].get("nextLink")
    return rows


def verdict(rows, vm_name):
    mine = [r for r in rows if r["resource"].lower().rsplit("/", 1)[-1] == vm_name.lower()]
    rh = [r for r in mine if any(k in (r["meter_subcategory"] + " " + r["meter"]).lower() for k in RED_HAT)]
    return {"vm": vm_name, "red_hat_rows": len(rh), "red_hat_cost": round(sum(r["cost"] for r in rh), 4),
            "billed": bool(rh)}
