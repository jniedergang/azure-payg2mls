"""Render the reports with fictional data, for the README screenshots.

    python3 docs/demo/make_reports.py OUT_DIR

No Azure access. The VM, resource group and IDs below are invented.
"""
import sys
from pathlib import Path

from payg2mls import cli, report
from payg2mls.state import Run

SUB = "00000000-0000-0000-0000-000000000000"
RG = "demo-rg"
NET = "/subscriptions/%s/resourceGroups/%s/providers/Microsoft.Network/" % (SUB, RG)


def main(out):
    out = Path(out)
    run = Run(str(out / "runs"), SUB, RG, "app01")
    a = {"verdict": "rhel-payg", "el_major": 9, "mls_offer": "susellc:suse-mls-9-byos:gen2", "path": "frontend",
         "blockers": [], "estimate_s": 150,
         "warnings": ["/etc/httpd/conf.d/app.conf is modified on the source: review it on the target",
                      "Accelerated networking is off on the source NIC; the target copies the setting"],
         "summary": {"size": "Standard_D4s_v5", "location": "westeurope", "zone": "1", "data_disks": 2,
                     "path": "frontend", "estimate_s": 150}}
    disks = [{"lun": 0, "name": "app01-data", "size_gb": 128, "sku": "Premium_LRS", "mount": "/data"},
             {"lun": 1, "name": "app01-logs", "size_gb": 32, "sku": "StandardSSD_LRS", "mount": "/var/log/app"}]
    net = [{"nic": "app01-nic", "nsg": NET + "networkSecurityGroups/app-nsg", "accelerated_networking": False,
            "name": "ipconfig1", "private_ip": "10.20.1.14", "public_ip": None,
            "lb_pools": [NET + "loadBalancers/app-lb/backendAddressPools/web"]}]
    report.write(out, "assess", "Assessment of app01", [
        ("Verdict", "rhel-payg, target offer %s, cutover path frontend, estimated downtime 150 s" % a["mls_offer"], "details"),
        ("Blockers", [], "danger"), ("Warnings", a["warnings"], "warning"), ("VM", a["summary"]),
        ("Data disks", disks), ("Network", net),
        ("Application Gateway pools by IP", [], "details"),
        ("Guest", {"os": "Red Hat Enterprise Linux 9.4 (Plow)", "pacemaker": False}, "details")],
        summary=cli._assess_card(a), meta=["resource group %s" % RG])

    blocked = dict(a, path="direct-ip", warnings=[], blockers=[
        "Pacemaker cluster detected (node app02): HA clusters need the SUSE High Availability extension",
        "Application data found on the OS disk under /opt/app: move it to a data disk first"])
    report.write(out, "assess-blocked", "Assessment of app02", [
        ("Blockers", blocked["blockers"], "danger"), ("Warnings", [], "warning"), ("VM", a["summary"])],
        summary=cli._assess_card(blocked), meta=["resource group %s" % RG])

    run.put("assessment", a)
    run.put("target", {"name": "app01-mls", "private_ip": "10.20.1.41"})
    run.put("services", ["httpd", "app-worker"])
    times = ["10:02:09", "10:02:24", "10:02:58", "10:03:13", "10:03:27", "10:03:39", "10:03:52", "10:04:24", "10:04:41",
             "10:04:55"]
    names = ["stop-target-services", "lb-add:app-lb/web", "stop-source", "detach:app01-data", "detach:app01-logs",
             "attach:app01-data", "attach:app01-logs", "start-target", "health", "lb-remove:app-lb/web"]
    for k, t in zip(names, times):
        run.state["steps"][k] = {"status": "done", "at": "2026-12-03T%sZ" % t, "error": None}
    report.write(out, "cutover", "Cutover of app01", [("Steps", cli._steps_rows(run), "steps")],
                 summary=cli._steps_card(run, True, "Cutover complete: the service runs on the target", "Cutover"),
                 meta=["resource group %s" % RG])

    d = {"packages_added": ["httpd", "mod_ssl", "jq"], "image_packages": 42, "units": ["app-worker.service"],
         "units_manual": ["tuned.service"], "users": ["appsvc:1500"], "users_conflict": [], "groups": ["appsvc:1500"],
         "groups_conflict": [], "system_users": ["apache"], "etc_files": ["/etc/httpd/conf.d/app.conf"],
         "fstab": ["UUID=1b2c... /data xfs defaults,nofail 0 0"], "ports": ["tcp/8443"], "firewall": ["http", "https"],
         "cron": ["appsvc: 15 2 * * * /opt/app/bin/purge"], "sysctl": ["vm.swappiness = 10"],
         "local_files": ["/opt/app: 318 files, 84.2 MiB"], "pip": ["PyYAML-6.0.1"], "containers": [],
         "selinux": ["httpd_can_network_connect (on , on)"], "ca_anchors": ["corp-root-ca.pem"],
         "vendor_packages": ["zabbix-agent (Zabbix LLC)"]}
    from payg2mls import target
    manual = target.manual_items(d)
    report.write(out, "compare", "Comparison of app01 and its target",
                 [("Manual review", manual, "warning"), ("Differences", cli.diff_rows(d))],
                 summary={"status": "warn", "label": "12 items for prepare to replay, %d to review by hand" % len(manual),
                          "facts": [("Target", "app01-mls"), ("Packages to add", 3), ("Firewall openings", 2),
                                    ("Local users", 1), ("Ports on source only", 1)]},
                 meta=["resource group %s" % RG])

    from payg2mls.doctor import Check, commands, summary
    checks = [Check("python", "ok", "Python 3.11"), Check("az", "ok", "Azure CLI 2.80.0"),
              Check("login", "ok", "Logged in", "ops@example.com"),
              Check("subscription", "ok", "Subscription", "demo-subscription (%s)" % SUB),
              Check("providers", "ok", "Resource providers", "all registered"),
              Check("rights", "fail", "Rights", "2 command(s) would fail",
                    "cutover: loadBalancers/backendAddressPools/join/action on demo-net-rg\n"
                    "rollback: loadBalancers/backendAddressPools/join/action on demo-net-rg\n"
                    "Ask for: Network Contributor on the network resource groups", blocks=["cutover", "rollback"]),
              Check("terms", "warn", "MLS offer terms", "accepted for: MLS 9",
                    "create-target from the catalogue needs them. A subscription administrator runs, once:\n"
                    "az vm image terms accept --urn susellc:suse-mls-8-byos:gen2:latest\n"
                    "az vm image terms accept --urn susellc:suse-mls-10-byos:gen2:latest"),
              Check("guest", "ok", "Guest app01", "run-command works")]
    report.write(out, "doctor", "Environment check", [
        ("Checks", [dict(status=c.status, check=c.title, detail=c.detail, fix=c.fix if c.status in ("fail", "warn") else "")
                    for c in checks], "checks"),
        ("Commands", [dict(command=k, available=o, blocked_by=w) for k, (o, w) in commands(checks).items()])],
        summary=summary(checks), meta=["resource group %s" % RG])


if __name__ == "__main__":
    main(sys.argv[1])
