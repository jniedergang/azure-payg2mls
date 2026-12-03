import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from payg2mls.azure import Az
from payg2mls.state import Run
from payg2mls.ui.server import make_server
from tests.fakes import FakeRunner, ok

SUB = "sub-1"
VMS = [{"name": "app01", "powerState": "VM running", "hardwareProfile": {"vmSize": "Standard_D2s_v5"},
        "storageProfile": {"imageReference": {"publisher": "RedHat", "offer": "RHEL"}}},
       {"name": "mls01", "powerState": "VM deallocated", "hardwareProfile": {"vmSize": "Standard_D2s_v5"},
        "storageProfile": {"imageReference": {"publisher": "susellc"}}}]


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        run = Run(self.dir, SUB, "rg1", "app01")
        run.put("assessment", {"path": "frontend", "blockers": ["b1"]})
        run.put("plan", [{"name": "stop-source", "kind": "stop-unmount", "args": {}}, {"name": "health", "kind": "health", "args": {}}])
        run.set_step("stop-source", "done")
        (run.dir / "assess.html").write_text("<p>assess report</p>", encoding="utf-8")
        Path(self.dir, "secret.html").write_text("nope", encoding="utf-8")
        self.runner = FakeRunner([ok("vm list -g rg1 -d", VMS)] * 3)
        self.calls = []

        def main(argv, confirm, ask):
            self.calls.append(argv)
            print("running %s" % argv[0])
            return 0 if confirm("Run step x (kind)?") else 1
        self.srv, self.token = make_server(self.dir, lambda sub: Az(runner=self.runner, subscription=sub, echo=lambda *a: None),
                                           main, subscription=SUB)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def req(self, path, body=None, token=True):
        r = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                                   headers={"X-Payg2mls-Token": self.token} if token is True else
                                   ({"X-Payg2mls-Token": token} if token else {}))
        try:
            with urllib.request.urlopen(r) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if resp.headers.get_content_type() == "application/json" else raw.decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def test_token_required(self):
        self.assertEqual(self.req("/api/session", token=None)[0], 403)
        self.assertEqual(self.req("/api/session", token="wrong")[0], 403)
        code, page = self.req("/?t=%s" % self.token, token=None)
        self.assertEqual(code, 200)
        self.assertIn("payg2mls", page)

    def test_vms_merge_saved_assessment(self):
        code, vms = self.req("/api/vms?rg=rg1")
        self.assertEqual(code, 200)
        app = next(v for v in vms if v["name"] == "app01")
        self.assertEqual((app["verdict"], app["path"], app["blockers"], app["steps_done"], app["steps_total"]),
                         ("rhel-payg", "frontend", 1, 1, 2))
        mls = next(v for v in vms if v["name"] == "mls01")
        self.assertEqual((mls["verdict"], mls["assessed"]), ("other", False))

    def test_bad_inputs(self):
        self.assertEqual(self.req("/api/vms?rg=a%20b")[0], 400)
        self.assertEqual(self.req("/api/run?vm=rg1")[0], 400)
        self.assertEqual(self.req("/report?vm=rg1/app01&name=../secret")[0], 404)
        self.assertEqual(self.req("/report?vm=../x/y&name=assess")[0], 404)

    def test_run_and_report(self):
        code, run = self.req("/api/run?vm=rg1/app01")
        self.assertEqual(code, 200)
        self.assertEqual(run["steps"]["stop-source"]["status"], "done")
        self.assertEqual([p["name"] for p in run["plan"]], ["stop-source", "health"])
        self.assertEqual(run["reports"], ["assess"])
        code, html = self.req("/report?vm=rg1/app01&name=assess")
        self.assertEqual((code, html), (200, "<p>assess report</p>"))

    def test_job_with_confirmation(self):
        self.assertEqual(self.req("/api/jobs", {"argv": ["rm", "-rf"]})[0], 400)
        self.assertEqual(self.req("/api/jobs", {"argv": "prepare"})[0], 400)
        code, job = self.req("/api/jobs", {"argv": ["prepare", "--vm", "rg1/app01"]})
        self.assertEqual(code, 202)
        self.assertEqual(self.req("/api/jobs", {"argv": ["assess", "--vm", "rg1/app01"]})[0], 409)
        prompt = None
        for _ in range(200):
            prompt = self.req("/api/job")[1]["prompt"]
            if prompt:
                break
            time.sleep(0.01)
        self.assertIn("Run step x", prompt["text"])
        self.assertEqual(self.req("/api/answer", {"id": prompt["id"], "value": True})[1], {"ok": True})
        for _ in range(200):
            job = self.req("/api/job")[1]
            if job["status"] != "running":
                break
            time.sleep(0.01)
        self.assertEqual((job["status"], job["rc"]), ("done", 0))
        self.assertIn("running prepare", "".join(job["log"]))
        self.assertEqual(self.calls[0][-4:], ["--run-dir", str(Path(self.dir).resolve()), "--subscription", SUB])


if __name__ == "__main__":
    unittest.main()
