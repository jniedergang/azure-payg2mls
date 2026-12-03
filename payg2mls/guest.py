"""Scripts inside VMs through az vm run-command. Output is truncated by Azure at ~4 KB,
so files come back through a temporary blob (Staging)."""
import secrets
import time
from pathlib import Path

from payg2mls.state import mask

FAIL = "PAYG2MLS_FAIL"
CONTAINER = "payg2mls"


class GuestError(Exception):
    pass


def parse_run_command(payload):
    msg = payload["value"][0]["message"]
    out = msg.split("[stdout]\n", 1)[1] if "[stdout]\n" in msg else ""
    out, _, err = out.partition("\n[stderr]\n")
    return out.strip("\n"), err.strip("\n")


class Guest:
    def __init__(self, az, rg):
        self.az, self.rg = az, rg

    def run(self, vm, script):
        # ERR covers failing commands; EXIT also covers an explicit 'exit 1', which run-command
        # does not report (its code says succeeded whatever the exit status)
        wrapped = ("set -e\ntrap 'echo %s line $LINENO' ERR\n"
                   "trap 'rc=$?; [ $rc -eq 0 ] || echo \"%s exit $rc\"' EXIT\n%s" % (FAIL, FAIL, script))
        payload = self.az.write("vm", "run-command", "invoke", "-g", self.rg, "-n", vm,
                                "--command-id", "RunShellScript", "--scripts", wrapped)
        if payload is None:  # dry-run
            return ""
        out, err = parse_run_command(payload)
        code = payload["value"][0].get("code", "")
        if FAIL in out or "succeeded" not in code:
            # short and masked: the message goes to state.json and the journal
            raise GuestError("%s on %s: %s %s" % (code, vm, mask(out)[-300:], mask(err)[-300:]))
        return out

    def fetch(self, vm, remote_path, staging, dest, cleanup=""):
        """cleanup runs in the guest after the upload, even a failed one, in the same
        run-command (each call costs about 30 s). The blob is deleted once downloaded."""
        blob = "%s-%s" % (vm, Path(remote_path).name)
        url = staging.upload_url(blob)
        self.run(vm, "rc=0; curl -sS -f -X PUT -H 'x-ms-blob-type: BlockBlob' --data-binary @%s '%s' || rc=$?\n"
                     "%s\n[ $rc -eq 0 ]" % (remote_path, url, cleanup or "true"))
        staging.download(blob, Path(dest))
        staging.delete_blob(blob)
        return Path(dest)


class Staging:
    def __init__(self, az, rg, location):
        self.az, self.rg, self.location = az, rg, location
        self.account, self._key = None, None

    def _find_existing(self):
        found = [a for a in self.az.json("storage", "account", "list", "-g", self.rg) or []
                 if (a.get("tags") or {}).get("purpose") == "payg2mls"]
        return found[0]["name"] if found else None

    def ensure(self, confirm=None):
        """confirm is asked only when a new account must be created (never for an
        existing, reused one); confirm=None (the default) never asks, for callers
        that already decided (tests, or an outer --yes)."""
        self.account = self._find_existing()
        if not self.account:
            self.account = "payg2mls" + secrets.token_hex(4)
            if confirm is not None and not confirm(
                    "Create temporary storage account %s in %s to transfer the inventory?" % (self.account, self.rg)):
                return False
            self.az.write("storage", "account", "create", "-g", self.rg, "-n", self.account, "-l", self.location,
                          "--sku", "Standard_LRS", "--allow-blob-public-access", "false", "--min-tls-version", "TLS1_2",
                          "--tags", "purpose=payg2mls")
            if self.az.dry_run:  # never read back an account that was not created
                self._key = ""
                return True
        keys = self.az.json("storage", "account", "keys", "list", "-g", self.rg, "-n", self.account)
        self._key = keys[0]["value"] if keys else ""
        self.az.write("storage", "container", "create", "--account-name", self.account,
                      "--account-key", self._key, "-n", CONTAINER)
        return True

    def _auth(self):
        return ["--account-name", self.account, "--account-key", self._key]

    def upload_url(self, blob):
        expiry = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(time.time() + 3600))
        sas = self.az.json("storage", "blob", "generate-sas", *self._auth(), "-c", CONTAINER, "-n", blob,
                           "--permissions", "cw", "--expiry", expiry)
        return "https://%s.blob.core.windows.net/%s/%s?%s" % (self.account, CONTAINER, blob, sas)

    def download(self, blob, dest):
        self.az.json("storage", "blob", "download", *self._auth(), "-c", CONTAINER, "-n", blob, "-f", str(dest))

    def delete_blob(self, blob):
        self.az.write("storage", "blob", "delete", *self._auth(), "-c", CONTAINER, "-n", blob)

    def delete(self):
        if self.account:
            self.az.write("storage", "account", "delete", "-g", self.rg, "-n", self.account, "--yes")
