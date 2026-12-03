"""A web assistant on fictional data, for the browser test and the README screenshot."""
import threading

from payg2mls.azure import Az
from payg2mls.state import Run
from payg2mls.ui.server import make_server
from tests.fakes import FakeRunner, ok

SUB = "00000000-0000-0000-0000-000000000000"
RHEL = {"publisher": "RedHat", "offer": "RHEL", "sku": "9-lvm-gen2"}
VMS = [{"name": "app01", "powerState": "VM running", "hardwareProfile": {"vmSize": "Standard_D4s_v5"}, "storageProfile": {"imageReference": RHEL}},
       {"name": "app02", "powerState": "VM running", "hardwareProfile": {"vmSize": "Standard_D2s_v5"}, "storageProfile": {"imageReference": RHEL}},
       {"name": "app03", "powerState": "VM running", "hardwareProfile": {"vmSize": "Standard_D2s_v5"}, "storageProfile": {"imageReference": RHEL}},
       {"name": "app01-mls", "powerState": "VM running", "hardwareProfile": {"vmSize": "Standard_D4s_v5"}, "storageProfile": {"imageReference": {}}}]
NAMES = ["stop-target-services", "lb-add:app-lb/web", "stop-source", "detach:app01-data", "attach:app01-data",
         "start-target", "health", "lb-remove:app-lb/web"]
TIMES = ["10:02:09", "10:02:24", "10:02:58", "10:03:13", "10:03:39", "10:04:24", "10:04:41", None]


def seed(run_dir):
    r = Run(run_dir, SUB, "demo-rg", "app01")
    r.put("assessment", {"verdict": "rhel-payg", "path": "frontend", "mls_offer": "susellc:suse-mls-9-byos:gen2",
                         "estimate_s": 150, "blockers": [], "warnings": []})
    r.put("target", {"name": "app01-mls", "private_ip": "10.20.1.41"})
    r.put("plan", [{"name": n, "kind": k, "args": a, "undo_kind": None, "undo_args": None} for n, k, a in [
        (NAMES[0], "stop-unmount", {"vm": "app01-mls", "services": ["httpd"]}),
        (NAMES[1], "pool-add", {"nic": "app01-mls-nic", "pool_id": "/subscriptions/x/loadBalancers/app-lb/backendAddressPools/web"}),
        (NAMES[2], "stop-unmount", {"vm": "app01", "services": ["httpd"], "luns": [0]}),
        (NAMES[3], "detach-disk", {"vm": "app01", "disk": "app01-data"}),
        (NAMES[4], "attach-disk", {"vm": "app01-mls", "disk_id": "/subscriptions/x/disks/app01-data", "lun": 0}),
        (NAMES[5], "mount-start", {"vm": "app01-mls", "services": ["httpd"], "luns": [0]}),
        (NAMES[6], "health", {"vm": "app01-mls"}),
        (NAMES[7], "pool-remove", {"nic": "app01-nic", "pool_id": "/subscriptions/x/loadBalancers/app-lb/backendAddressPools/web"})]])
    for n, t in zip(NAMES, TIMES):
        if t:
            r.set_step(n, "done")
            r.state["steps"][n]["at"] = "2026-12-03T%sZ" % t
    r.save()
    (r.dir / "assess.html").write_text("<h1 style='font-family:system-ui'>Assessment of app01</h1>", encoding="utf-8")
    Run(run_dir, SUB, "demo-rg", "app02").put("assessment", {"path": "direct-ip", "blockers": ["Pacemaker cluster detected"]})
    return r


def start(run_dir, main):
    seed(run_dir)
    runner = FakeRunner([ok("vm list -g demo-rg -d", VMS)] * 50)
    srv, token = make_server(run_dir, lambda sub: Az(runner=runner, subscription=sub, echo=lambda *a: None), main, subscription=SUB)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/?t=%s" % (srv.server_address[1], token)
