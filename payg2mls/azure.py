"""Single entry point to the az CLI. Reads always run; writes are skipped in dry-run."""
import json
import re
import shlex
import subprocess

from payg2mls.state import mask


class AzError(Exception):
    def __init__(self, code, message, cmd):
        super().__init__("%s: %s" % (code, message))
        self.code, self.message, self.cmd = code, message, cmd


def subprocess_runner(args):
    p = subprocess.run(args, capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


_CODE = re.compile(r"Code: (\w+)|\((\w+)\)")


def _parse_error(err):
    m = _CODE.search(err or "")
    code = (m.group(1) or m.group(2)) if m else "AzCliError"
    lines = [l for l in (err or "").splitlines() if l.strip() and not l.startswith("WARNING")]
    msg = next((l.split("Message:", 1)[1].strip() for l in lines if "Message:" in l), lines[0] if lines else "")
    return code, msg


def _redact(cmd):
    """Hide secret-bearing argv values (account keys, guest script bodies) wherever
    the command line is echoed or logged. The raw cmd is kept elsewhere for execution."""
    redacted = list(cmd)
    for i, a in enumerate(redacted):
        if i + 1 >= len(redacted):
            continue
        if a == "--account-key":
            redacted[i + 1] = "***"
        elif a == "--scripts":
            redacted[i + 1] = "<script, %d bytes>" % len(redacted[i + 1])
    return redacted


class Az:
    def __init__(self, runner=subprocess_runner, subscription=None, dry_run=False, echo=print):
        self.runner, self.subscription, self.dry_run, self.echo = runner, subscription, dry_run, echo
        self.planned = []

    def _cmd(self, args):
        cmd = ["az"] + list(args)
        if self.subscription and "--subscription" not in cmd:
            cmd += ["--subscription", self.subscription]
        return cmd + ["-o", "json"]

    def _run(self, args):
        cmd = self._cmd(args)
        rc, out, err = self.runner(cmd)
        if rc != 0:
            code, msg = _parse_error(err)
            raise AzError(code, msg, _redact(cmd))
        return json.loads(out) if out.strip() else None

    def json(self, *args):
        return self._run(args)

    def write(self, *args):
        if self.dry_run:
            cmd = ["az"] + list(args)
            self.planned.append(cmd)
            line = " ".join(shlex.quote(a) for a in _redact(cmd))
            self.echo("[dry-run] " + mask(line))
            return None
        return self._run(args)
