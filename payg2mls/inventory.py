"""Collect the guest inventory and diff a source against a target."""
import base64
import re
import tarfile
from pathlib import Path

REQUIRED = ["os-release", "version-id", "packages", "units-enabled", "users", "groups", "fstab"]
RHEL_ONLY = re.compile(r"^(redhat-|rhui-|insights-|subscription-manager|rhc|rhsm|dnf-plugin-subscription-manager|"
                       r"python3-subscription-manager|libdnf-plugin-subscription-manager|kpatch)")
RHEL_UNITS = re.compile(r"^(rhsm|rhcd|insights|rhel-)")
RHEL_FILES = re.compile(r"^(/boot/|/etc/(rhsm|dnf/plugins/subscription-manager|yum.repos.d/(rh-|redhat)|waagent.conf|chrony.conf))")
SYSTEM_MOUNTS = {"/", "/boot", "/boot/efi", "/home", "/tmp", "/usr", "/var", "/var/log", "/var/log/audit",
                 "/var/tmp", "/opt", "none", "swap"}
SCRIPT = Path(__file__).parent / "inventory" / "collect.sh"


def collect(guest, staging, vm, dest_dir):
    script = base64.b64encode(SCRIPT.read_bytes()).decode()
    guest.run(vm, "command -v tar >/dev/null || dnf -q -y install tar >/dev/null\n"
                  "echo %s | base64 -d > /var/tmp/payg2mls-collect.sh\n"
                  "bash /var/tmp/payg2mls-collect.sh /var/tmp/payg2mls-inv\n"
                  "tar -C /var/tmp -czf /var/tmp/payg2mls-inv.tgz payg2mls-inv" % script)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    tgz = guest.fetch(vm, "/var/tmp/payg2mls-inv.tgz", staging, dest_dir / ("%s-inventory.tgz" % vm),
                      cleanup="rm -rf /var/tmp/payg2mls-collect.sh /var/tmp/payg2mls-inv /var/tmp/payg2mls-inv.tgz")
    with tarfile.open(tgz) as t:
        # Safe extraction: use filter="data" if available (Python 3.12+), else plain extractall
        if hasattr(tarfile, "data_filter"):
            t.extractall(dest_dir / vm, filter="data")
        else:
            t.extractall(dest_dir / vm)
    return dest_dir / vm / "payg2mls-inv"


def _lines(p):
    return [l for l in p.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()] if p.exists() else []


def load(inv_dir):
    inv_dir = Path(inv_dir)
    for name in REQUIRED:
        if not (inv_dir / name).exists():
            raise ValueError("inventory incomplete: %s missing in %s" % (name, inv_dir))
    files = ["packages", "packages-added", "units-enabled", "users", "groups", "system-users", "etc-modified",
             "etc-unowned", "fstab", "listening", "firewall-open", "cron", "sysctl", "app-dirs", "units-owner"]
    inv = {f: _lines(inv_dir / f) for f in files}
    inv["os"] = (inv_dir / "os-release").read_text(encoding="utf-8", errors="replace").strip()
    inv["version"] = (inv_dir / "version-id").read_text(encoding="utf-8", errors="replace").strip()
    inv["pacemaker"] = _lines(inv_dir / "pacemaker") == ["yes"]
    return inv


def _missing(a, b):
    sb = set(b)
    return sorted({x for x in a if x not in sb})


def _ports(lines):
    return {"%s %s" % (l.split()[0], l.split()[1].rsplit(":", 1)[-1]) for l in lines if len(l.split()) >= 2}


def _cron(lines):
    blocks, user = {}, None
    for l in lines:
        if l.startswith("## "):
            user = l.rsplit("/", 1)[-1]
            blocks[user] = []
        elif user:
            blocks[user].append(l)
    return blocks


def diff(src, dst):
    d = {
        "packages_added": [p for p in _missing(src["packages-added"], dst["packages"]) if not RHEL_ONLY.match(p)],
        "image_packages": len([p for p in _missing(src["packages"], dst["packages"])
                               if not RHEL_ONLY.match(p) and p not in src["packages-added"]]),
        "units": [],
        "units_manual": [],
        "users": [], "users_conflict": [], "groups": [], "groups_conflict": [],
        "system_users": _missing(src["system-users"], dst["system-users"]),
        "etc_files": [f for f in _missing(src["etc-modified"] + src["etc-unowned"], dst["etc-modified"] + dst["etc-unowned"])
                      if not RHEL_FILES.match(f)],
        "fstab": [],
        "ports": sorted(_ports(src["listening"]) - _ports(dst["listening"])),
        "firewall": _missing(src["firewall-open"], dst["firewall-open"]),
        "cron": [],
        "sysctl": _missing(src["sysctl"], dst["sysctl"]),
    }
    # name or id already taken on the target with another pairing: replaying would fail or
    # merge two identities, so these go to manual review
    for key, src_l, dst_l, taken in (("users", src["users"], dst["users"], dst["system-users"]),
                                     ("groups", src["groups"], dst["groups"], [])):
        pairs = [x.split(":")[:2] for x in dst_l]
        names, ids = {p[0] for p in pairs} | set(taken), {p[1] for p in pairs if len(p) > 1}
        for entry in src_l:
            name, xid = entry.split(":")[:2]
            if [name, xid] in pairs:
                continue
            d[key + "_conflict" if name in names or xid in ids else key].append(entry)
    # A user whose primary GID is one of a conflicting group's GID would fail its own
    # "useradd -g <gid>" on the target: send it to manual review too, not just the group.
    conflicted_gids = {g.split(":")[1] for g in d["groups_conflict"]}
    if conflicted_gids:
        for entry in list(d["users"]):
            parts = entry.split(":")
            if len(parts) >= 5 and parts[2] in conflicted_gids:
                d["users"].remove(entry)
                d["users_conflict"].append(entry)
    owner = dict(l.split(None, 1) for l in src["units-owner"] if len(l.split()) == 2)
    added = set(src["packages-added"])
    for u in _missing(src["units-enabled"], dst["units-enabled"]):
        if RHEL_UNITS.match(u):
            continue
        # no owner file (older inventory): replay everything as before
        auto = not owner or owner.get(u) == "-" or owner.get(u) in added
        d["units" if auto else "units_manual"].append(u)
    dst_mounts = {l.split()[1] for l in dst["fstab"] if len(l.split()) > 1}
    d["fstab"] = [l for l in src["fstab"] if len(l.split()) > 1 and l.split()[1] not in SYSTEM_MOUNTS
                  and l.split()[1] not in dst_mounts]
    s_cron, t_cron = _cron(src["cron"]), _cron(dst["cron"])
    for user, lines in sorted(s_cron.items()):
        miss = [l for l in lines if l not in t_cron.get(user, []) and "rhui" not in l and "insights" not in l]
        if miss:
            d["cron"].append({"user": user, "lines": miss})
    return d


def has_gaps(d):
    return any(v for k, v in d.items() if k != "image_packages")
