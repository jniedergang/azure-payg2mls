"""Environment check before a migration: tools, Azure session, providers, rights, offer terms.

Every check is read-only. In interactive mode a failed check offers its fix (login,
subscription, provider registration) and applies it only after confirmation. The MLS offer
terms are never accepted here: that is a contractual commitment for the subscription.
"""
import fnmatch
import sys
from dataclasses import dataclass, field

from payg2mls.azure import Az, AzError
from payg2mls import repos
from payg2mls.guest import Guest, GuestError

PROVIDERS = ("Microsoft.Compute", "Microsoft.Network", "Microsoft.Storage",
             "Microsoft.MarketplaceOrdering", "Microsoft.CostManagement")
MLS_MAJORS = ("8", "9", "10")
TERMS_URN = "susellc:suse-mls-%s-byos:gen2:latest"
PERMISSIONS = "https://management.azure.com/subscriptions/%s/resourceGroups/%s/providers/Microsoft.Authorization/permissions?api-version=2022-04-01"

_READ = ["Microsoft.Compute/virtualMachines/read", "Microsoft.Network/networkInterfaces/read"]
_RUN = ["Microsoft.Compute/virtualMachines/runCommand/action"]
_STAGING = ["Microsoft.Storage/storageAccounts/read", "Microsoft.Storage/storageAccounts/write",
            "Microsoft.Storage/storageAccounts/listKeys/action"]
# actions each command needs on the resource group of the VM
VM_RG_ACTIONS = {
    "assess": _READ + _RUN + _STAGING,
    "create-target": _READ + _RUN + ["Microsoft.Compute/virtualMachines/write", "Microsoft.Network/networkInterfaces/write",
                                     "Microsoft.Compute/disks/write"],
    "create-target --adopt": _READ + _RUN,
    "compare": _READ + _RUN + _STAGING,
    "prepare": _READ + _RUN,
    "cutover": _READ + _RUN + ["Microsoft.Compute/virtualMachines/write", "Microsoft.Compute/disks/read",
                               "Microsoft.Network/networkInterfaces/write"],
    "rollback": _READ + _RUN + ["Microsoft.Compute/virtualMachines/write", "Microsoft.Compute/disks/read",
                                "Microsoft.Network/networkInterfaces/write"],
    "billing": ["Microsoft.CostManagement/query/action"],
    "retire-source": _READ + ["Microsoft.Compute/virtualMachines/deallocate/action", "Microsoft.Compute/virtualMachines/delete",
                              "Microsoft.Compute/disks/delete", "Microsoft.Network/networkInterfaces/delete"],
}
# actions on the resource groups of the network resources the VM uses (--vm only)
NET_ACTIONS = {
    "subnet": ("Microsoft.Network/virtualNetworks/subnets/join/action", ("create-target",)),
    "nsg": ("Microsoft.Network/networkSecurityGroups/join/action", ("create-target",)),
    "lb_pool": ("Microsoft.Network/loadBalancers/backendAddressPools/join/action", ("cutover", "rollback")),
    "nat_rule": ("Microsoft.Network/loadBalancers/inboundNatRules/join/action", ("cutover", "rollback")),
    "appgw_pool": ("Microsoft.Network/applicationGateways/backendAddressPools/join/action", ("cutover", "rollback")),
    "public_ip": ("Microsoft.Network/publicIPAddresses/join/action", ("cutover", "rollback")),
}
ROLES = ("Contributor on the resource group, or Virtual Machine Contributor + Network Contributor + "
         "Storage Account Contributor; Network Contributor on the network resource groups; "
         "Cost Management Reader for billing")


@dataclass
class Check:
    key: str
    status: str  # ok, warn, fail, skip
    title: str
    detail: str = ""
    fix: str = ""
    blocks: list = field(default_factory=list)  # commands this result makes impossible


NETWORK_FIX = ("This host reaches Azure only through a proxy? Set HTTPS_PROXY (and NO_PROXY for private addresses).\n"
               "TLS inspected by the proxy? Point REQUESTS_CA_BUNDLE at a PEM file holding the corporate CA.\n"
               "See docs/offline-install.md")
_NETWORK = ("ssl", "certificate", "proxy", "connection", "timed out", "name or service not known", "max retries")


def _network_error(e):
    text = ("%s %s" % (e.code, e.message)).lower()
    return any(k in text for k in _NETWORK)


def _allowed(action, perms):
    a = action.lower()
    for p in perms:
        if any(fnmatch.fnmatchcase(a, x.lower()) for x in p.get("actions", [])) and \
                not any(fnmatch.fnmatchcase(a, x.lower()) for x in p.get("notActions", [])):
            return True
    return False


def _rg_of(rid):
    p = rid.split("/")
    return p[4] if len(p) > 4 and p[3].lower() == "resourcegroups" else None


class Doctor:
    def __init__(self, az, rg=None, vm=None, interactive=False, ask=None, login=None, out=None,
                 python=sys.version_info):
        self.az, self.rg, self.vm, self.interactive = az, rg, vm, interactive
        self.bare = Az(runner=az.runner, echo=az.echo)  # for commands that refuse --subscription
        self.ask = ask or (lambda q: input(q))
        self.login = login
        self.out = out or (lambda line: print(line, file=sys.stderr))
        self.python = python
        self.checks = []
        self.sub_id = None

    # -- helpers
    def _add(self, c):
        self.checks.append(c)
        self.out("  %-5s %s%s" % (c.status.upper(), c.title, ": " + c.detail if c.detail else ""))
        if c.fix and c.status in ("fail", "warn"):
            for line in c.fix.splitlines():
                self.out("        " + line)
        return c

    def _yes(self, question):
        if not self.interactive:
            return False
        try:
            return self.ask("        %s [y/N] " % question).strip().lower() in ("y", "yes")
        except EOFError:
            return False

    def _skip(self, key, title, why):
        return self._add(Check(key, "skip", title, why))

    # -- checks
    def run(self):
        py = "%d.%d" % tuple(self.python[:2])
        self._add(Check("python", "ok" if tuple(self.python[:2]) >= (3, 9) else "fail", "Python " + py,
                        fix="" if tuple(self.python[:2]) >= (3, 9) else "Install Python 3.9 or later: https://www.python.org/downloads/"))
        if not self._check_az() or not self._check_login():
            for key, title in (("subscription", "Subscription"), ("providers", "Resource providers"),
                               ("rights", "Rights"), ("terms", "MLS offer terms")):
                self._skip(key, title, "needs a working, logged-in az CLI")
            return self.checks
        self._check_subscription()
        self._check_providers()
        self._check_rights()
        self._check_terms()
        if self.vm:
            self._check_guest()
        return self.checks

    def _check_az(self):
        try:
            v = self.bare.json("version")
        except (OSError, AzError) as e:
            self._add(Check("az", "fail", "Azure CLI", "not found or not working (%s)" % e,
                            "Install it: https://learn.microsoft.com/cli/azure/install-azure-cli "
                            "(or use Azure Cloud Shell, where it is ready)", blocks=["all"]))
            return False
        ver = (v or {}).get("azure-cli", "?")
        if ver.startswith("2.91."):
            self._add(Check("az", "warn", "Azure CLI " + ver,
                            "this version can hide Azure error messages ('content for this response was already consumed')",
                            "If an error is unreadable, send the same request with 'az rest', or run 'az upgrade'"))
        else:
            self._add(Check("az", "ok", "Azure CLI " + ver))
        return True

    def _check_login(self):
        for attempt in (1, 2):
            try:
                acc = self.az.json("account", "show")
                self.sub_id = acc["id"]
                self._add(Check("login", "ok", "Logged in", "%s" % acc.get("user", {}).get("name", "")))
                return True
            except AzError as e:
                if attempt == 1 and self.login and self._yes("Not logged in to Azure. Run 'az login' now?"):
                    self.login()
                    continue
                if _network_error(e):
                    self._add(Check("login", "fail", "Azure session", "Azure cannot be reached (%s)" % str(e)[:160],
                                    NETWORK_FIX, blocks=["all"]))
                else:
                    self._add(Check("login", "fail", "Azure session", "not logged in (%s)" % e.code,
                                    "Run: az login   (add --use-device-code on a machine without a browser)", blocks=["all"]))
                return False
        return False

    def _check_subscription(self):
        if self.az.subscription:
            self._add(Check("subscription", "ok", "Subscription", "%s (given with --subscription)" % self.sub_id))
            return
        subs = self.bare.json("account", "list") or []
        current = next((s for s in subs if s.get("isDefault")), {"id": self.sub_id, "name": self.sub_id})
        if len(subs) > 1 and self.interactive:
            self.out("        %d subscriptions available:" % len(subs))
            for i, s in enumerate(subs, 1):
                self.out("        %2d. %s (%s)%s" % (i, s.get("name"), s.get("id"), "  <- current" if s.get("isDefault") else ""))
            try:
                choice = self.ask("        Number to switch to, Enter to keep the current one: ").strip()
            except EOFError:
                choice = ""
            if choice.isdigit() and 1 <= int(choice) <= len(subs) and subs[int(choice) - 1] is not current:
                current = subs[int(choice) - 1]
                self.bare.write("account", "set", "--subscription", current["id"])
                self.sub_id = current["id"]
        self._add(Check("subscription", "ok", "Subscription", "%s (%s)" % (current.get("name"), current.get("id")),
                        fix="" if len(subs) < 2 else "Another one: az account set --subscription <id>, or --subscription"))

    def _check_providers(self):
        missing = []
        for ns in PROVIDERS:
            try:
                state = self.az.json("provider", "show", "-n", ns, "--query", "registrationState")
            except AzError:
                state = "unknown"
            if state != "Registered":
                missing.append((ns, state))
        if not missing:
            self._add(Check("providers", "ok", "Resource providers", "all registered"))
            return
        names = ", ".join("%s (%s)" % m for m in missing)
        registered = []
        if self._yes("Register %s now (takes a few minutes, needs rights on the subscription)?" % ", ".join(m[0] for m in missing)):
            for ns, _ in missing:
                try:
                    self.az.write("provider", "register", "-n", ns)
                    registered.append(ns)
                except AzError as e:
                    self.out("        could not register %s: %s" % (ns, e.code))
        if registered and len(registered) == len(missing):
            self._add(Check("providers", "warn", "Resource providers", "registration started for %s" % ", ".join(registered),
                            "Check again in a few minutes: payg2mls doctor"))
        else:
            blocks = ["billing"] if all(m[0] == "Microsoft.CostManagement" for m in missing) else ["all"]
            self._add(Check("providers", "fail", "Resource providers", "not registered: " + names,
                            "\n".join("az provider register -n %s" % m[0] for m in missing), blocks=blocks))

    def _perms(self, rg):
        try:
            return self.az.json("rest", "--method", "get", "--url", PERMISSIONS % (self.sub_id, rg)).get("value", [])
        except AzError as e:
            return e

    def _network_scopes(self):
        """(rg, action, commands) for the network resources the VM uses."""
        vm = self.az.json("vm", "show", "-g", self.rg, "-n", self.vm)
        scopes = []
        for ref in vm["networkProfile"]["networkInterfaces"]:
            nic = self.az.json("network", "nic", "show", "--ids", ref["id"])
            refs = [("nsg", (nic.get("networkSecurityGroup") or {}).get("id"))]
            for c in nic.get("ipConfigurations", []):
                refs.append(("subnet", (c.get("subnet") or {}).get("id")))
                refs.append(("public_ip", (c.get("publicIPAddress") or {}).get("id")))
                refs += [("lb_pool", p["id"]) for p in c.get("loadBalancerBackendAddressPools") or []]
                refs += [("nat_rule", p["id"]) for p in c.get("loadBalancerInboundNatRules") or []]
                refs += [("appgw_pool", p["id"]) for p in c.get("applicationGatewayBackendAddressPools") or []]
            for kind, rid in refs:
                if rid:
                    action, cmds = NET_ACTIONS[kind]
                    scopes.append((_rg_of(rid), action, cmds))
        return scopes

    def _check_rights(self):
        if not self.rg:
            self._skip("rights", "Rights", "give --rg or --vm to check the rights on a resource group")
            return
        cache, missing = {}, {}  # missing: command -> [(rg, action)]

        def need(rg, action, cmds):
            if rg not in cache:
                cache[rg] = self._perms(rg)
            perms = cache[rg]
            if isinstance(perms, AzError) or not _allowed(action, perms):
                for c in cmds:
                    missing.setdefault(c, []).append((rg, action))

        for cmd, actions in VM_RG_ACTIONS.items():
            for a in actions:
                need(self.rg, a, (cmd,))
        if self.vm:
            try:
                for rg, action, cmds in self._network_scopes():
                    need(rg, action, cmds)
            except AzError as e:
                self._add(Check("vm", "fail", "VM %s/%s" % (self.rg, self.vm), "cannot be read (%s)" % e.code,
                                "Check the name and that your account can read it", blocks=["all"]))
        unreadable = [rg for rg, p in cache.items() if isinstance(p, AzError)]
        if not missing:
            self._add(Check("rights", "ok", "Rights", "every command is allowed on %s" % ", ".join(sorted(cache))))
            return
        lines = ["%s: %s" % (c, ", ".join(sorted({"%s on %s" % (a.split("/", 1)[1], rg) for rg, a in m})))
                 for c, m in missing.items()]
        detail = "cannot read the rights on %s" % ", ".join(unreadable) if unreadable else \
            "%d command(s) would fail" % len(missing)
        self._add(Check("rights", "fail", "Rights", detail,
                        "\n".join(lines) + "\nAsk for: " + ROLES, blocks=sorted(missing)))

    def _check_terms(self):
        accepted, unreadable = [], False
        for major in MLS_MAJORS:
            try:
                t = self.az.json("vm", "image", "terms", "show", "--urn", TERMS_URN % major)
                if t and t.get("accepted"):
                    accepted.append(major)
            except AzError:
                unreadable = True
        cmd = "\n".join("az vm image terms accept --urn " + TERMS_URN % m for m in MLS_MAJORS if m not in accepted)
        if len(accepted) == len(MLS_MAJORS):
            self._add(Check("terms", "ok", "MLS offer terms", "accepted for MLS 8, 9 and 10"))
        elif unreadable and not accepted:
            # an account that cannot read the terms usually cannot accept them either, and
            # nothing proves they are accepted: deploying from the catalogue is likely to fail
            self._add(Check("terms", "warn", "MLS offer terms", "cannot be read with this account",
                            "A subscription administrator can check and accept them:\n" + cmd +
                            "\nOr create the MLS VM yourself and use: create-target --adopt NAME",
                            blocks=["create-target"]))
        else:
            self._add(Check("terms", "warn", "MLS offer terms",
                            "accepted for: %s" % (", ".join("MLS " + m for m in accepted) or "none"),
                            "create-target from the catalogue needs them. A subscription administrator runs, once:\n" + cmd +
                            "\nOr create the MLS VM yourself and use: create-target --adopt NAME",
                            blocks=[] if accepted else ["create-target"]))

    def _check_guest(self):
        title = "Guest %s" % self.vm
        try:
            state = self.az.json("vm", "get-instance-view", "-g", self.rg, "-n", self.vm, "--query",
                                 "instanceView.statuses[?starts_with(code, 'PowerState/')].code | [0]")
        except AzError as e:
            self._add(Check("guest", "fail", title, "cannot be read (%s)" % e.code, blocks=["assess", "compare", "prepare"]))
            return
        if state != "PowerState/running":
            self._add(Check("guest", "fail", title, "not running (%s)" % state,
                            "Start it: az vm start -g %s -n %s" % (self.rg, self.vm), blocks=["assess", "compare", "prepare"]))
            return
        self.out("        running a harmless 'echo' in the guest through run-command (about 30 s)...")
        try:
            out = Guest(self.az, self.rg).run(self.vm, "echo payg2mls-doctor-ok")
        except (AzError, GuestError) as e:
            self._add(Check("guest", "fail", title, "run-command failed (%s)" % str(e)[:200],
                            "The Azure VM agent (waagent) must be running in the guest: systemctl status waagent",
                            blocks=["assess", "compare", "prepare"]))
            return
        ok = "payg2mls-doctor-ok" in out
        self._add(Check("guest", "ok" if ok else "fail", title, "run-command works" if ok else "unexpected output",
                        blocks=[] if ok else ["assess", "compare", "prepare"]))
        if ok:
            self._check_repos()

    def _check_repos(self):
        title = "SUSE repositories seen from %s" % self.vm
        self.out("        checking the repositories and the registration in the guest (read only, up to a few minutes)...")
        try:
            r = repos.parse(Guest(self.az, self.rg).run(self.vm, repos.script([])))
        except (AzError, GuestError) as e:
            self._add(Check("repos", "warn", title, "the check could not run (%s)" % str(e)[:200]))
            return
        try:
            major = int((r["version"] or "").split(".")[0])
        except ValueError:
            major = None
        r = repos.evaluate(r, major)
        detail = "%d repositories answer, registration: %s" % (sum(x["ok"] for x in r["repos"]),
                                                              "; ".join(r["registration"]) or "none")
        fix = "" if r["status"] == "ok" else "\n".join(r["findings"] + [
            "Register the system with SUSE Manager (or RMT/SCC) and check that the subnet reaches its repositories: "
            "a new MLS system in this subnet will need them."])
        self._add(Check("repos", r["status"], title, detail, fix, blocks=["prepare"] if r["status"] == "fail" else []))


def commands(checks):
    """Which commands will work, given the checks: {command: (ok, reason)}."""
    out = {}
    for cmd in VM_RG_ACTIONS:
        reasons = [c.title for c in checks if c.status in ("fail", "warn") and ("all" in c.blocks or cmd in c.blocks)]
        out[cmd] = (not reasons, ", ".join(reasons))
    return out


def summary(checks):
    fails = [c for c in checks if c.status == "fail"]
    warns = [c for c in checks if c.status == "warn"]
    usable = commands(checks)
    n_ok = sum(1 for ok, _ in usable.values() if ok)
    if fails:
        status, label = "bad", "%d check%s failed" % (len(fails), "s" * (len(fails) > 1))
    elif warns:
        status, label = "warn", "Ready, with %d warning%s" % (len(warns), "s" * (len(warns) > 1))
    else:
        status, label = "ok", "Everything is in place"
    return {"status": status, "pill": {"bad": "Not ready", "warn": "Ready", "ok": "Ready"}[status], "label": label,
            "facts": [("Checks passed", sum(c.status == "ok" for c in checks)), ("Warnings", len(warns)),
                      ("Failed", len(fails)), ("Commands available", "%d of %d" % (n_ok, len(usable)))]}
