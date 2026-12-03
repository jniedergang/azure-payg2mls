"""Local web assistant: HTTP routes over the run directory and the job runner.

Bound to 127.0.0.1. Every request carries the session token (header X-Payg2mls-Token,
or t= in the query for the first page load and report frames); no cookies, so no
cross-site request can act on the operator's behalf.
"""
import hmac
import json
import re
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from payg2mls import facts
from payg2mls.azure import AzError
from payg2mls.ui.jobs import Busy, Jobs

ALLOWED = {"doctor", "assess", "create-target", "compare", "prepare", "cutover", "rollback", "billing", "retire-source"}
PAGE = Path(__file__).with_name("index.html")
_NAME = re.compile(r"^[a-z][a-z-]*$")
_PART = re.compile(r"^[A-Za-z0-9._()-]+$")  # Azure resource group and VM names


def _split_vm(value):
    if not value or value.count("/") != 1:
        return None
    rg, name = value.split("/")
    return (rg, name) if _PART.match(rg) and _PART.match(name) else None


class App:
    def __init__(self, run_dir, az_factory, main, subscription=None):
        self.run_dir = Path(run_dir).resolve()
        self.az = az_factory(subscription)
        self.subscription = subscription
        self.jobs = Jobs(main)

    def sub_id(self):
        if not self.subscription:
            self.subscription = self.az.json("account", "show")["id"]
        return self.subscription

    def run_state(self, rg, name):
        f = self.run_dir / self.sub_id() / rg / name / "state.json"
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None

    def vms(self, rg):
        out = []
        for vm in self.az.json("vm", "list", "-g", rg, "-d") or []:
            st = self.run_state(rg, vm["name"]) or {}
            a = st.get("data", {}).get("assessment") or {}
            steps = st.get("steps", {})
            plan = st.get("data", {}).get("plan") or []
            out.append({"name": vm["name"], "verdict": facts.image_verdict(vm),
                        "size": (vm.get("hardwareProfile") or {}).get("vmSize"), "power": vm.get("powerState"),
                        "assessed": bool(a), "path": a.get("path"), "blockers": len(a.get("blockers") or []),
                        "steps_done": sum(1 for s in steps.values() if s.get("status") == "done"),
                        "steps_total": len(plan) or len(steps)})
        return out

    def run(self, rg, name):
        st = self.run_state(rg, name) or {"steps": {}, "data": {}}
        d = self.run_dir / self.sub_id() / rg / name
        reports = sorted(p.stem for p in d.glob("*.html")) if d.exists() else []
        data = st.get("data", {})
        return {"steps": st.get("steps", {}), "plan": data.get("plan") or [], "assessment": data.get("assessment"),
                "target": data.get("target"), "services": data.get("services"), "reports": reports,
                "history": len(st.get("history") or [])}

    def report_path(self, vm, name):
        if not _NAME.match(name or ""):
            return None
        if vm:
            parts = _split_vm(vm)
            if not parts:
                return None
            base = self.run_dir / self.sub_id() / parts[0] / parts[1]
        else:
            base = self.run_dir
        p = (base / ("%s.html" % name)).resolve()
        return p if p.is_file() and self.run_dir in p.parents else None

    def start(self, argv):
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or argv[0] not in ALLOWED:
            raise ValueError("command not allowed")
        argv = list(argv) + ["--run-dir", str(self.run_dir)]
        if self.subscription and "--subscription" not in argv:
            argv += ["--subscription", self.subscription]
        return self.jobs.start(argv)


def handler(app, token):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # the terminal belongs to the operator, not to the access log
            pass

        def _authorized(self, q):
            got = self.headers.get("X-Payg2mls-Token") or (q.get("t") or [""])[0]
            return hmac.compare_digest(got.encode(), token.encode())

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def _route(self, method):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self._authorized(q):
                return self._send(403, {"error": "missing or wrong session token"})
            try:
                if method == "GET":
                    return self._get(u.path, q)
                return self._post(u.path)
            except AzError as e:
                return self._send(502, {"error": "%s: %s" % (e.code, e.message)})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def _get(self, path, q):
            one = lambda k: (q.get(k) or [""])[0]
            if path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if path == "/api/session":
                return self._send(200, {"subscription": app.sub_id(), "run_dir": str(app.run_dir)})
            if path == "/api/vms":
                if not _PART.match(one("rg")):
                    return self._send(400, {"error": "resource group name expected"})
                return self._send(200, app.vms(one("rg")))
            if path == "/api/run":
                parts = _split_vm(one("vm"))
                if not parts:
                    return self._send(400, {"error": "vm must be RESOURCE_GROUP/NAME"})
                return self._send(200, app.run(*parts))
            if path == "/api/job":
                return self._send(200, app.jobs.current())
            if path == "/report":
                p = app.report_path(one("vm"), one("name"))
                if not p:
                    return self._send(404, {"error": "no such report"})
                return self._send(200, p.read_bytes(), "text/html; charset=utf-8")
            return self._send(404, {"error": "not found"})

        def _post(self, path):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"error": "JSON body expected"})
            if path == "/api/jobs":
                try:
                    return self._send(202, app.start(body.get("argv")))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                except Busy:
                    return self._send(409, {"error": "a command is already running"})
            if path == "/api/answer":
                ok = app.jobs.answer(body.get("id"), body.get("value"))
                return self._send(200 if ok else 409, {"ok": ok})
            return self._send(404, {"error": "not found"})
    return H


def make_server(run_dir, az_factory, main, port=0, token=None, subscription=None):
    token = token or secrets.token_urlsafe(24)
    app = App(run_dir, az_factory, main, subscription)
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler(app, token))
    srv.daemon_threads = True
    srv.app = app
    return srv, token
