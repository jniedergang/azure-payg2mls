"""Collect the guest inventory and diff a source against a target."""
import base64
import pkgutil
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
def collect_script():
    """The guest inventory script; pkgutil also reads it from a zipapp (.pyz)."""
    return pkgutil.get_data("payg2mls", "inventory/collect.sh").decode("utf-8")


def collect(guest, staging, vm, dest_dir):
    script = base64.b64encode(collect_script().encode("utf-8")).decode()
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
             "etc-unowned", "fstab", "listening", "firewall-open", "cron", "sysctl", "app-dirs", "units-owner",
             "local-files", "pip", "containers", "selinux", "ca-anchors", "packages-vendor", "iface-bindings"]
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
        "local_files": _local_files(src["local-files"], dst["local-files"]),
        "pip": sorted(p for p in src["pip"] if _pip_name(p) not in {_pip_name(x) for x in dst["pip"]}),
        "containers": _containers(src["containers"], dst["containers"]),
        "selinux": _selinux(src["selinux"], dst["selinux"]),
        "ca_anchors": _missing(src["ca-anchors"], dst["ca-anchors"]),
        "vendor_packages": _vendor_packages(src, dst),
        "iface_bindings": [l for l in dict.fromkeys(src["iface-bindings"]) if l not in set(dst["iface-bindings"])],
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


def _local_files(src, dst):
    """Directories holding files that no package owns, missing or with fewer files on the target."""
    def parse(lines):
        out = {}
        for l in lines:
            p = l.rsplit(None, 2)
            if len(p) == 3 and p[1].isdigit() and p[2].isdigit():
                out[p[0]] = (int(p[1]), int(p[2]))
        return out
    s, t = parse(src), parse(dst)
    return ["%s: %d files, %.1f MiB" % (d, n, b / (1 << 20)) for d, (n, b) in sorted(s.items())
            if t.get(d, (0, 0))[0] < n]


def _pip_name(entry):
    return entry.rsplit("-", 1)[0].lower().replace("_", "-")


def _selinux(src, dst):
    """Mode difference, then local customizations (booleans, file contexts, ports) the target lacks, in source order."""
    out = []
    smode, tmode = (src[:1] or [""])[0], (dst[:1] or [""])[0]
    if smode and tmode and smode != tmode:
        out.append("mode: %s on the source, %s on the target" % (smode, tmode))
    have = set(dst[1:])
    out += [l for l in dict.fromkeys(src[1:]) if l not in have and not l.startswith("SELinux ")]
    return out


def _containers(src, dst):
    """Containers of the source (engine, name, image, status) with no container of the same engine and name on the target."""
    key = lambda l: tuple(l.split()[:2])
    have = {key(l) for l in dst}
    return [l for l in src if key(l) not in have]


def _vendor_packages(src, dst):
    present = set(dst["packages"])
    out = []
    for l in src["packages-vendor"]:
        name, _, vendor = l.partition("\t")
        if name not in present and vendor and vendor not in ("Red Hat, Inc.", "(none)"):
            out.append("%s (%s)" % (name, vendor))
    return sorted(out)


def has_gaps(d):
    return any(v for k, v in d.items() if k != "image_packages")
