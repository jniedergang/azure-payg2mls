"""Are the SUSE Liberty Linux / MLS repositories there and reachable? Checked in the guest,
read only, before anything changes.

The source is already converted and sits in the subnet the target will use (path B even keeps
its NIC, IP and NSG): what it reaches now, the new system will reach. A fresh MLS BYOS disk has
no repository until it is registered; without repositories, prepare cannot install the
packages the source added and the system gets no updates.
"""
import base64
import re

_SCRIPT = r'''trap - ERR; set +e
pk=$(echo %(b64)s | base64 -d)
echo "version $(. /etc/os-release; echo "$VERSION_ID")"
for id in $(dnf -q repolist --enabled 2>/dev/null | awk 'NR>1{print $1}'); do
  url=$(awk -v id="$id" '/^\[/{s=($0=="["id"]")} s && /^(baseurl|mirrorlist|metalink) *=/{sub(/^[^=]*= */,""); print; exit}' /etc/yum.repos.d/*.repo 2>/dev/null)
  host=$(echo "$url" | sed -E 's#^[a-z]+://([^/:]+).*#\1#'); host=${host:--}
  if timeout 120 dnf -q makecache --refresh --disablerepo='*' --enablerepo="$id" >/dev/null 2>/tmp/payg2mls-repo.err
  then echo "repo $id ok $host"
  else echo "repo $id fail $host $(grep -v '^\s*$' /tmp/payg2mls-repo.err | tail -1 | cut -c1-100)"; fi
done
rm -f /tmp/payg2mls-repo.err
for s in venv-salt-minion salt-minion; do
  systemctl is-active -q "$s" 2>/dev/null || continue
  m=$(grep -h -s '^master:' /etc/venv-salt-minion/minion.d/*.conf /etc/salt/minion.d/*.conf /etc/salt/minion | head -1 | awk '{print $2}')
  echo "reg suma $s ${m:--}"
done
[ -f /etc/yum.repos.d/susemanager:channels.repo ] && echo "reg suma-channels yes"
command -v SUSEConnect >/dev/null 2>&1 && echo "reg suseconnect $(SUSEConnect --status-text 2>/dev/null | grep -c -i -w registered)"
if [ -n "$pk" ]; then
  avail=$(dnf -q repoquery --available --qf '%%{name}\n' $pk 2>/dev/null | sort -u)
  for p in $pk; do echo "$avail" | grep -qxF "$p" || echo "missing $p"; done | head -40
fi
exit 0
'''


def script(packages):
    b64 = base64.b64encode(" ".join(packages).encode()).decode()
    return _SCRIPT % {"b64": b64}


def parse(out):
    r = {"version": None, "repos": [], "registration": [], "missing": []}
    for line in out.splitlines():
        p = line.split()
        if not p:
            continue
        if p[0] == "version" and len(p) > 1:
            r["version"] = p[1]
        elif p[0] == "repo" and len(p) >= 4:
            r["repos"].append({"id": p[1], "ok": p[2] == "ok", "host": p[3], "error": " ".join(p[4:])})
        elif p[0] == "reg":
            r["registration"].append(" ".join(p[1:]))
        elif p[0] == "missing" and len(p) > 1:
            r["missing"].append(p[1])
    return r


def _registered(reg):
    for line in reg:
        p = line.split()
        if p[0] in ("suma", "suma-channels"):
            return True
        if p[0] == "suseconnect" and len(p) > 1 and p[1] != "0":
            return True
    return False


def evaluate(r, major):
    """Add "status" (ok, warn, fail) and "findings" (one sentence each) to a parsed result."""
    findings, fail = [], False
    if not r["repos"]:
        fail = True
        findings.append("no repository is enabled: the system gets no updates and prepare cannot install packages")
    for x in r["repos"]:
        if not x["ok"]:
            findings.append("repository %s (%s) does not answer: %s" % (x["id"], x["host"], x["error"] or "no detail"))
    if r["repos"] and major is not None and not any(
            re.search(r"(sll|res|liberty|mls)\D{0,4}%d(\D|$)" % major, x["id"], re.I) for x in r["repos"]):
        findings.append("no SUSE Liberty Linux / MLS repository for EL%d among the enabled ones (%s)"
                        % (major, ", ".join(x["id"] for x in r["repos"])))
    if not _registered(r["registration"]):
        findings.append("the system is not registered (no SUSE Manager agent, no SUSEConnect registration)")
    if r["missing"]:
        findings.append("%d packages the source added are not provided by its repositories (prepare cannot "
                        "install them on a new system): %s" % (len(r["missing"]), ", ".join(r["missing"])))
    out = dict(r)
    out["findings"] = findings
    out["status"] = "fail" if fail else ("warn" if findings else "ok")
    return out


def check(guest, vm, major, packages=()):
    return evaluate(parse(guest.run(vm, script(list(packages)))), major)
