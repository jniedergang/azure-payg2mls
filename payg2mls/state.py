"""Per-VM run directory: state.json (steps and facts) and an append-only journal."""
import json
import re
import time
from pathlib import Path

_SIG = re.compile(r"(sig=)[^&\s'\"]+")


def mask(text):
    return _SIG.sub(r"\1***", text)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


_now = now


class Run:
    def __init__(self, root, subscription, rg, vm):
        root = Path(root)
        self.dir = root / subscription / rg / vm
        # inventories hold user lists, cron lines and config paths: owner only
        for d in (root, root / subscription, root / subscription / rg, self.dir):
            if not d.exists():
                d.mkdir(mode=0o700, parents=True)
                d.chmod(0o700)  # mkdir mode is filtered by the umask
        self.dir.chmod(0o700)
        self._file = self.dir / "state.json"
        if self._file.exists():
            self.state = json.loads(self._file.read_text(encoding="utf-8"))
        else:
            self.state = {"subscription": subscription, "rg": rg, "vm": vm, "steps": {}, "data": {}}
            self.save()

    def save(self):
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self._file)

    def log(self, msg):
        with open(self.dir / "journal.log", "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (_now(), mask(msg)))

    def step(self, name):
        return self.state["steps"].get(name, {})

    def set_step(self, name, status, **data):
        entry = self.state["steps"].setdefault(name, {})
        entry.update(data)
        entry["status"] = status
        entry["at"] = _now()
        self.save()
        self.log("step %s -> %s" % (name, status))

    def put(self, key, value):
        self.state["data"][key] = value
        self.save()

    def get(self, key, default=None):
        return self.state["data"].get(key, default)

    def archive_rollback(self):
        """A fully rolled-back cutover is finished: archive its steps, plan, services and
        park IP (with a timestamp) and clear them, so the next cutover is built from
        whatever facts and target are current instead of resuming the stale one."""
        self.state.setdefault("history", []).append({
            "at": now(), "steps": self.state["steps"], "plan": self.state["data"].get("plan"),
            "services": self.state["data"].get("services"), "park_ip": self.state["data"].get("park_ip"),
        })
        self.state["steps"] = {}
        for key in ("plan", "services", "park_ip"):
            self.state["data"].pop(key, None)
        self.save()
        self.log("cutover archived (fully rolled back)")
