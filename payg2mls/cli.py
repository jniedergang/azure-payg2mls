"""payg2mls command line."""
import argparse
import dataclasses
import json
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from payg2mls import assess as assess_mod, billing, doctor, facts, health, inventory, report, repos, retire, target
from payg2mls.azure import Az, AzError
from payg2mls import __version__
from payg2mls.engine import rollback as do_rollback, run_steps
from payg2mls.guest import Guest, GuestError, Staging
from payg2mls.plan import Step, cutover_steps
from payg2mls.state import Run, mask
from payg2mls.steps import Executor


def make_confirm(yes):
    def confirm(msg):
        if yes:
            return True
        # Prompt on stderr, never stdout: --json callers need a clean stdout to parse.
        print(msg + " [y/N] ", end="", file=sys.stderr, flush=True)
        return input().strip().lower() in ("y", "yes")
    return confirm


def _check_spec(spec):
    try:
        return health.validate(spec)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))


def _parser():
    p = argparse.ArgumentParser(prog="payg2mls", description="Move Azure RHEL PAYG VMs to SUSE MLS BYOS (blue/green).")
    p.add_argument("--version", action="version", version="payg2mls " + __version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, help_):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("--vm", required=True, help="source VM as RESOURCE_GROUP/NAME")
        sp.add_argument("--subscription")
        sp.add_argument("--run-dir", default="runs")
        sp.add_argument("--yes", action="store_true", help="answer yes to every confirmation")
        sp.add_argument("--dry-run", action="store_true", help="print Azure writes, execute none")
        sp.add_argument("--json", action="store_true", help="machine-readable output")
        return sp

    a = add("assess", "read-only on the VM; may create a temporary staging storage account after confirmation")
    a.add_argument("--app-stop-start", type=int, default=60)
    a.add_argument("--force", action="store_true", help="re-assess even though cutover steps are recorded")
    c = add("create-target", "create the MLS target VM on a parking IP")
    c.add_argument("--force", action="store_true", help="replace the target even though cutover steps are recorded")
    c.add_argument("--name")
    c.add_argument("--park-ip", help="parking private IP of the new VM (required unless --adopt)")
    c.add_argument("--adopt", metavar="NAME", help="use an existing MLS VM of the source subnet instead of creating one")
    c.add_argument("--ssh-key", default=str(Path.home() / ".ssh" / "id_ed25519.pub"))
    c.add_argument("--register-script", help="script run in the target to register it (SUMA/RMT)")
    add("compare", "inventory source and target, report the gaps")
    add("prepare", "replay safe configuration items on the target")
    for name in ("cutover", "rollback"):
        x = add(name, "%s source <-> target" % name)
        x.add_argument("--services", default="", help="comma-separated systemd units of the application")
        x.add_argument("--park-ip", help="static IP given to the source (direct-IP path); with several IP configurations, "
                       "one per configuration, comma-separated, in the order shown by assess")
        check = x.add_mutually_exclusive_group() if name == "cutover" else x
        check.add_argument("--check", type=_check_spec, help="tcp:<host>:<port> or http(s) URL"
                           + ("" if name == "cutover" else "; checked against the source after the rollback"))
        if name == "cutover":
            check.add_argument("--no-check", action="store_true", help="cut over without any health check")
        x.add_argument("--probe-vm", help="VM in the same network that runs the check")
    b = add("billing", "Red Hat meter still billed?")
    b.add_argument("--since", required=True)
    add("retire-source", "deallocate then delete the source VM")
    d = sub.add_parser("doctor", help="check that everything is in place (tools, Azure session, rights, offer terms)")
    d.add_argument("--rg", help="resource group whose rights to check")
    d.add_argument("--vm", help="source VM as RESOURCE_GROUP/NAME: also checks its network resource groups and run-command")
    d.add_argument("--subscription")
    d.add_argument("--run-dir", default="runs")
    d.add_argument("--non-interactive", action="store_true", help="never prompt, never fix anything")
    d.add_argument("--json", action="store_true", help="machine-readable output")
    u = sub.add_parser("ui", help="local web assistant on 127.0.0.1 (same run directory as the CLI)")
    u.add_argument("--port", type=int, default=8765)
    u.add_argument("--run-dir", default="runs")
    u.add_argument("--subscription")
    u.add_argument("--no-browser", action="store_true", help="print the URL without opening a browser")
    return p


def _isolate_for_dry_run(run_root, sub_id, rg, name):
    """A --dry-run invocation must never leave state a later real run could read back
    (e.g. steps marked 'done' while no az write ever happened: see the cutover bug this
    fixes). Copy whatever real state exists into a throwaway directory and work there."""
    real_dir = run_root / sub_id / rg / name
    tmp_root = Path(tempfile.mkdtemp(prefix="payg2mls-dryrun-"))
    if real_dir.exists():
        shutil.copytree(real_dir, tmp_root / sub_id / rg / name)
    print("dry-run: working on a throwaway copy of the run state (%s); nothing is written back" % tmp_root,
          file=sys.stderr)
    return tmp_root


def main(argv=None, az_factory=None, confirm=None, ask=None, login=None):
    args = _parser().parse_args(argv)
    if args.cmd == "doctor":
        return cmd_doctor(args, az_factory, ask, login)
    if args.cmd == "ui":
        return cmd_ui(args)
    if "/" not in args.vm:
        print("--vm must be RESOURCE_GROUP/NAME", file=sys.stderr)
        return 2
    rg, name = args.vm.split("/", 1)
    az = (az_factory or (lambda a: Az(subscription=a.subscription, dry_run=a.dry_run,
                                                    echo=lambda m: print(m, file=sys.stderr))))(args)
    sub_id = args.subscription or (az.json("account", "show")["id"] if az else "unknown")
    run_root = Path(args.run_dir)
    if args.dry_run:
        run_root = _isolate_for_dry_run(run_root, sub_id, rg, name)
    run = Run(run_root, sub_id, rg, name)
    confirm = confirm or make_confirm(args.yes)
    previous = _trap_sigterm()
    try:
        return COMMANDS[args.cmd](args, az, run, rg, name, confirm)
    except (AzError, GuestError, RuntimeError, ValueError, KeyError) as e:
        msg = mask(str(e))
        run.log("error: %s" % msg)
        print("error: %s" % msg, file=sys.stderr)
        return 3
    except EOFError:
        run.log("error: no terminal for confirmation")
        print("error: no terminal for confirmation, use --yes", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        run.log("interrupted")
        print("interrupted: the step in progress is recorded as failed; resume or roll back", file=sys.stderr)
        return 130
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        if args.dry_run:
            shutil.rmtree(run_root, ignore_errors=True)


def cmd_doctor(args, az_factory, ask=None, login=None):
    if args.vm and "/" not in args.vm:
        print("--vm must be RESOURCE_GROUP/NAME", file=sys.stderr)
        return 2
    rg, vm = (args.vm.split("/", 1) if args.vm else (args.rg, None))
    args.dry_run = False
    az = (az_factory or (lambda a: Az(subscription=a.subscription, echo=lambda m: print(m, file=sys.stderr))))(args)
    interactive = not args.non_interactive and (ask is not None or sys.stdin.isatty())
    login = login or (lambda: subprocess.run(["az", "login"]).returncode)
    print("payg2mls doctor", file=sys.stderr)
    checks = doctor.Doctor(az, rg, vm, interactive=interactive, ask=ask, login=login).run()
    usable = doctor.commands(checks)
    card = doctor.summary(checks)
    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    h, _ = report.write(run_dir, "doctor", "Environment check", [
        ("Checks", [dict(status=c.status, check=c.title, detail=c.detail, fix=c.fix if c.status in ("fail", "warn") else "")
                    for c in checks], "checks"),
        ("Commands", [dict(command=k, available=ok_, blocked_by=why) for k, (ok_, why) in usable.items()])],
        summary=card, meta=["resource group %s" % rg] if rg else None)
    text = "\n%s\nAvailable: %s\nNot available: %s\nReport: %s" % (
        card["label"], ", ".join(k for k, (o, _) in usable.items() if o) or "none",
        ", ".join(k for k, (o, _) in usable.items() if not o) or "none", h)
    _out(args, {"summary": card, "checks": [dataclasses.asdict(c) for c in checks],
                "commands": {k: o for k, (o, _) in usable.items()}, "report": str(h)}, text)
    return 1 if any(c.status == "fail" for c in checks) else 0


def cmd_ui(args):
    from payg2mls.ui.server import make_server
    import webbrowser
    srv, token = make_server(args.run_dir, lambda sub: Az(subscription=sub, echo=lambda m: print(m, file=sys.stderr)),
                             lambda argv, confirm, ask: main(argv, confirm=confirm, ask=ask),
                             port=args.port, subscription=args.subscription)
    url = "http://127.0.0.1:%d/?t=%s" % (srv.server_address[1], token)
    print("payg2mls web assistant: %s\nKeep this URL private (it carries the session token). Ctrl-C to stop." % url,
          file=sys.stderr)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def _sigterm(signum, frame):
    raise KeyboardInterrupt()


def _trap_sigterm():
    """SIGTERM kills Python without unwinding: turn it into an interrupt so the step in
    progress is recorded instead of staying 'pending'."""
    try:
        return signal.signal(signal.SIGTERM, _sigterm)
    except ValueError:  # not the main thread
        return None


def _out(args, payload, text):
    print(json.dumps(payload, indent=2, default=str) if args.json else text)


def _staging(az, rg, run, confirm):
    s = Staging(az, rg, run.get("facts")["location"])
    if not s.ensure(confirm):
        return None
    return s


def _rollback_complete(run):
    """True once every undoable step of a recorded cutover has been undone. A step with no
    undo_kind (health, stop-target-services) legitimately stays 'done' forever: it is not
    what decides whether the rollback as a whole is finished."""
    steps = run.state["steps"]
    if not steps:
        return False
    plan = {p["name"]: p for p in (run.get("plan") or [])}
    for name, entry in steps.items():
        if entry.get("status") in ("failed", "pending", "undoing"):
            return False
        p = plan.get(name)
        has_undo = bool(p["undo_kind"]) if p else True  # legacy run, no persisted plan: be conservative
        if has_undo and entry.get("status") != "undone":
            return False
    return True


def _cutover_recorded(args, run):
    """After a cutover started, facts and target describe the migrated world: overwriting
    them would make no sense to resume or roll back, so it takes --force."""
    if not run.state["steps"] or args.force:
        return False
    if _rollback_complete(run):
        print("a previous cutover for this VM was fully rolled back: use --force to start fresh", file=sys.stderr)
    else:
        print("cutover steps are recorded for this VM: roll back or finish first, or use --force", file=sys.stderr)
    return True


def cmd_assess(args, az, run, rg, name, confirm):
    if _cutover_recorded(args, run):
        return 1
    f = facts.collect(az, rg, name)
    run.put("facts", _slim(f))
    if getattr(az, "dry_run", False):  # the guest inventory needs run-command writes and a staging account
        _out(args, {"dry_run": True, "vm": name, "facts": _slim(f)},
             "dry-run: Azure facts read; guest inventory skipped (needs run-command and a staging storage account)")
        return 0
    guest = Guest(az, rg)
    staging = _staging(az, rg, run, confirm)
    if staging is None:
        print("staging storage account creation refused", file=sys.stderr)
        return 1
    inv_dir = inventory.collect(guest, staging, name, run.dir / "inventory")
    inv = inventory.load(inv_dir)
    a = assess_mod.evaluate(f, inv, args.app_stop_start)
    a["repos"] = _repos(guest, name, a["el_major"], inv)
    a["warnings"] += ["Repositories: %s" % x for x in a["repos"].get("findings", [])]
    run.put("assessment", a)
    h, _ = report.write(run.dir, "assess", "Assessment of %s" % name, [
        ("Verdict", "%s, target offer %s, cutover path %s, estimated downtime %d s"
         % (a["verdict"], a["mls_offer"], a["path"], a["estimate_s"]), "details"),
        ("Blockers", a["blockers"], "danger"), ("Warnings", a["warnings"], "warning"), ("VM", a["summary"]),
        ("Data disks", f["data_disks"] or []), ("Network", [dict(order=i, nic=n["name"], nsg=n.get("nsg_id"), accelerated_networking=n.get("accelerated_networking"), **c)
                     for i, (n, c) in enumerate(facts.layout(f["nics"]), 1)]),
        ("Application Gateway pools by IP", f["appgw_ip_pools"], "details"),
        ("Repositories", [dict(repository=x["id"], host=x["host"], answers="yes" if x["ok"] else "no", error=x["error"])
                          for x in a["repos"].get("repos", [])] or "none enabled"),
        ("Registration", a["repos"].get("registration") or ["not registered"], "details"),
        ("Guest", {"os": inv["os"], "pacemaker": inv["pacemaker"]}, "details")],
        summary=_assess_card(a), meta=["resource group %s" % rg])
    _out(args, a, "Report: %s\nBlockers: %d, warnings: %d" % (h, len(a["blockers"]), len(a["warnings"])))
    return 1 if a["blockers"] else 0


def _repos(guest, name, major, inv):
    """Repository check in the source (read only). A failure to run it is reported, never fatal."""
    pkgs = [p for p in inv.get("packages-added", []) if not inventory.RHEL_ONLY.match(p)]
    try:
        return repos.check(guest, name, major, pkgs)
    except GuestError as e:
        return {"status": "warn", "findings": ["the check could not run: %s" % e], "repos": [], "registration": []}


def diff_rows(d):
    """One row per inventory difference, for the compare report."""
    return [{"difference": k.replace("_", " "), "count": len(v) if isinstance(v, list) else v,
             "items": v if isinstance(v, list) else "not replayed (image packages)"} for k, v in d.items()]


def _assess_card(a):
    if a["blockers"]:
        status, label = "bad", "%d blocker%s to resolve before the cutover" % (len(a["blockers"]), "s" * (len(a["blockers"]) > 1))
    elif a["verdict"] != "rhel-payg":
        status, label = "warn", "Not a Red Hat PAYG image: no Red Hat meter is expected"
    else:
        status, label = "ok", "Ready for a blue/green cutover"
    return {"status": status, "label": label, "facts": [
        ("Source image", a["verdict"]), ("Target offer", a["mls_offer"]), ("Cutover path", a["path"]),
        ("Estimated downtime", "about %d s" % a["estimate_s"]), ("Warnings", len(a["warnings"]))]}


def _steps_rows(run):
    """In the order the steps last changed (state.json may store them sorted by name): a
    rollback report then reads in the order the undo ran."""
    rows = [dict(step=k, **{x: v.get(x) for x in ("status", "at", "error")}) for k, v in run.state["steps"].items()]
    return sorted(rows, key=lambda r: r["at"] or "~")


def _steps_card(run, ok_, done_label, what):
    rows = _steps_rows(run)
    failed = [r["step"] for r in rows if r["status"] == "failed"]
    label = done_label if ok_ else "%s stopped%s" % (what, " at %s" % failed[0] if failed else "")
    t = run.get("target") or {}
    return {"status": "ok" if ok_ else "bad", "pill": "Done" if ok_ else "Stopped", "label": label, "facts": [
        ("Path", (run.get("assessment") or {}).get("path")), ("Target", t.get("name")),
        ("Services", run.get("services")),
        ("Steps", "%d of %d %s" % (sum(r["status"] in ("done", "undone") for r in rows), len(rows),
                                   "done" if what == "Cutover" else "settled"))]}


def _slim(f):
    out = {k: v for k, v in f.items() if k != "vm"}
    out["vm"] = {"name": f["vm"]["name"], "id": f["vm"]["id"]}
    return out


def cmd_create_target(args, az, run, rg, name, confirm):
    if _cutover_recorded(args, run):
        return 1
    a = run.get("assessment")
    if not a:
        print("run assess first", file=sys.stderr)
        return 1
    if a["blockers"]:
        print("blocked: %s" % "; ".join(a["blockers"]), file=sys.stderr)
        return 1
    f = run.get("facts")
    f["vm"]["resourceGroup"] = rg
    if args.adopt:
        t = target.adopt_target(az, Guest(az, rg), rg, args.adopt, f["subnet_id"],
                                Path(args.register_script) if args.register_script else None, source=f)
        for w in t.get("warnings", []):
            print("warning: %s" % w, file=sys.stderr)
        run.put("target", t)
        _out(args, t, "Target %s adopted (%s)" % (t["name"], t["private_ip"]))
        return 0
    if not args.park_ip:
        print("--park-ip is required unless --adopt is given", file=sys.stderr)
        return 2
    urn = facts.latest_mls_urn(az, f["location"], a["el_major"])
    tname = args.name or (name + "-mls")
    if not confirm("Create %s from %s on %s?" % (tname, urn, args.park_ip)):
        return 1
    t = target.create_target(az, Guest(az, rg), f, urn, tname, args.park_ip, Path(args.ssh_key),
                             Path(args.register_script) if args.register_script else None)
    if t is None:  # dry-run: create_target skips the read-back of a VM that was never created
        _out(args, {"dry_run": True, "name": tname, "urn": urn, "park_ip": args.park_ip},
             "dry-run: would create %s from %s on %s" % (tname, urn, args.park_ip))
        return 0
    run.put("target", t)
    _out(args, t, "Target %s created (%s)" % (t["name"], t["private_ip"]))
    return 0


def _diff(az, run, rg, name, confirm):
    t = run.get("target")
    guest = Guest(az, rg)
    staging = _staging(az, rg, run, confirm)
    if staging is None:
        return None
    src = inventory.load(inventory.collect(guest, staging, name, run.dir / "inventory"))
    dst = inventory.load(inventory.collect(guest, staging, t["name"], run.dir / "inventory"))
    d = inventory.diff(src, dst)
    run.put("diff", d)
    return d


def cmd_compare(args, az, run, rg, name, confirm):
    if not run.get("target"):
        print("run create-target first", file=sys.stderr)
        return 1
    if getattr(az, "dry_run", False):
        _out(args, {"dry_run": True}, "dry-run: compare skipped (needs run-command and a staging storage account)")
        return 0
    d = _diff(az, run, rg, name, confirm)
    if d is None:
        print("staging storage account creation refused", file=sys.stderr)
        return 1
    manual = target.manual_items(d)
    sections = [("Manual review", manual, "warning")]
    sections.append(("Differences", diff_rows(d)))
    replay = sum(len(d.get(k) or []) for k in ("packages_added", "units", "users", "groups", "fstab", "firewall", "cron", "sysctl"))
    card = {"status": "warn" if manual else "ok",
            "label": "%d item%s for prepare to replay, %d to review by hand" % (replay, "s" * (replay != 1), len(manual)),
            "facts": [("Target", run.get("target")["name"]), ("Packages to add", len(d.get("packages_added") or [])),
                      ("Firewall openings", len(d.get("firewall") or [])), ("Local users", len(d.get("users") or [])),
                      ("Ports on source only", len(d.get("ports") or []))]}
    h, _ = report.write(run.dir, "compare", "Comparison of %s and its target" % name, sections,
                        summary=card, meta=["resource group %s" % rg])
    _out(args, d, "Report: %s\nGaps: %s" % (h, "yes" if inventory.has_gaps(d) else "none"))
    return 0


def cmd_prepare(args, az, run, rg, name, confirm):
    d, t = run.get("diff"), run.get("target")
    if not d or not t:
        print("run compare first", file=sys.stderr)
        return 1
    script = target.prepare_script(d)
    manual = target.manual_items(d)
    # In --json mode the script still needs to be reviewable before confirming, just not on stdout.
    print(script, file=sys.stderr if args.json else sys.stdout)
    if not confirm("Run this script on %s?" % t["name"]):
        return 1
    Guest(az, rg).run(t["name"], script)
    _out(args, {"script": script, "manual": manual}, "\n".join(manual))
    return 0


def _requested_services(args):
    return [s for s in (args.services or "").split(",") if s]


def _locked_services_park(args, run, label):
    """Once a run has recorded services/park-ip (cutover already started, or a prior
    cutover for rollback), that recorded plan is authoritative: a differing
    --services/--park-ip is refused rather than silently redirecting an in-progress run."""
    services, park = run.get("services") or [], run.get("park_ip")
    requested = _requested_services(args)
    if (requested and requested != services) or (args.park_ip and args.park_ip != park):
        print("%s already recorded for this run with services=%s park-ip=%s: "
              "--services/--park-ip must match or be omitted" % (label, ",".join(services), park), file=sys.stderr)
        return None
    return services, park


def _plan(run, services, park):
    """The plan recorded at the first cutover run is authoritative for resume and rollback:
    facts or target re-read later describe a half-migrated world. It is (re)built only
    while no step has been recorded, or for a run recorded before plans were persisted."""
    saved = run.get("plan")
    if saved and run.state["steps"]:
        return [Step(**d) for d in saved]
    f, t, a = run.get("facts"), run.get("target"), run.get("assessment")
    steps = cutover_steps(f, t, services, park, a["path"])
    unknown = sorted(set(run.state["steps"]) - {x.name for x in steps})
    if unknown:  # recorded by an older version with other step names: never guess the mapping
        raise RuntimeError("recorded steps %s are not in the rebuilt plan (run recorded by an older payg2mls): "
                           "resume or roll back with the version that started it" % ", ".join(unknown))
    run.put("plan", [dataclasses.asdict(x) for x in steps])
    return steps


def _executor(args, az, rg):
    guest = Guest(az, rg)
    check = None
    if args.check:
        check = lambda vm: health.check(args.check, guest=guest, probe_vm=args.probe_vm)
    return Executor(az, guest, rg, check)


def cmd_cutover(args, az, run, rg, name, confirm):
    if not run.get("target") or not run.get("assessment"):
        print("run assess and create-target first", file=sys.stderr)
        return 1
    a = run.get("assessment")
    if a["blockers"]:
        print("blocked: %s" % "; ".join(a["blockers"]), file=sys.stderr)
        return 1
    if not args.check and not args.no_check:
        print("--check is required (or --no-check to cut over without a health check)", file=sys.stderr)
        return 2
    if _rollback_complete(run):  # that attempt is finished: start fresh, not a resume
        run.archive_rollback()
    if run.state["steps"]:  # resuming: the already-recorded plan is authoritative
        locked = _locked_services_park(args, run, "cutover")
        if locked is None:
            return 2
        services, park = locked
    else:
        services, park = _requested_services(args), args.park_ip
        if run.get("facts")["data_disks"] and not services:
            print("--services is required when data disks move: the application must stop before "
                  "its disks are unmounted", file=sys.stderr)
            return 2
    if a["path"] == "direct-ip" and not park:
        print("--park-ip is required for the direct-IP path", file=sys.stderr)
        return 2
    if a["path"] == "direct-ip":
        need = len(facts.layout(run.get("facts")["nics"]))
        given = len([x for x in park.split(",") if x.strip()])
        if given != need:
            print("--park-ip needs one address per IP configuration of the source: %d IP configurations, %d given "
                  "(comma-separated, primary first, then by NIC and IP configuration name)" % (need, given), file=sys.stderr)
            return 2
    run.put("services", services)
    run.put("park_ip", park)
    steps = _plan(run, services, park)
    ok_ = run_steps(run, steps, _executor(args, az, rg), confirm)
    h, _ = report.write(run.dir, "cutover", "Cutover of %s" % name, [("Steps", _steps_rows(run), "steps")],
                        summary=_steps_card(run, ok_, "Cutover complete: the service runs on the target", "Cutover"),
                        meta=["resource group %s" % rg])
    run.put("plan_path", str(h))
    _out(args, {"ok": ok_, "report": str(h), "estimated_downtime_s": a["estimate_s"]},
         "Cutover %s. Report: %s" % ("done" if ok_ else "stopped", h))
    return 0 if ok_ else 1


def cmd_rollback(args, az, run, rg, name, confirm):
    if not run.state["steps"]:
        print("nothing to roll back", file=sys.stderr)
        return 1
    locked = _locked_services_park(args, run, "rollback")
    if locked is None:
        return 2
    services, park = locked
    steps = _plan(run, services, park)
    ok_ = do_rollback(run, steps, _executor(args, az, rg), confirm)
    healthy = None  # not checked
    if ok_ and args.check and not getattr(az, "dry_run", False):
        healthy = health.check(args.check, guest=Guest(az, rg), probe_vm=args.probe_vm)
        run.log("source health after rollback: %s" % ("up" if healthy else "DOWN"))
    card = _steps_card(run, ok_ and healthy is not False, "Rollback complete: the service runs on the source", "Rollback")
    card["facts"].append(("Source health", {None: "not checked", True: "up", False: "DOWN"}[healthy]))
    h, _ = report.write(run.dir, "rollback", "Rollback of %s" % name,
                        [("Steps", _steps_rows(run), "steps"),
                         ("Source health", {None: "not checked", True: "up", False: "DOWN"}[healthy])],
                        summary=card, meta=["resource group %s" % rg])
    _out(args, {"ok": ok_, "health": healthy, "report": str(h)},
         "Rollback %s%s. Report: %s" % ("done" if ok_ else "stopped",
                                        "" if healthy is None else ", source health %s" % ("up" if healthy else "DOWN"), h))
    return 0 if ok_ and healthy is not False else 1


def cmd_billing(args, az, run, rg, name, confirm):
    rows = billing.query(az, run.state["subscription"], rg, args.since)
    t = run.get("target") or {}
    verdicts = [billing.verdict(rows, name)] + ([billing.verdict(rows, t["name"])] if t else [])
    billed = [v["vm"] for v in verdicts if v["billed"]]
    card = {"status": "bad" if billed else "ok",
            "pill": "Billed" if billed else "Clear",
            "label": "Red Hat meter still billed for %s" % ", ".join(billed) if billed else "No Red Hat meter billed",
            "facts": [(v["vm"], "%.2f billed to Red Hat" % v["red_hat_cost"] if v["billed"] else "no Red Hat meter")
                      for v in verdicts] + [("Since", args.since), ("Cost rows", len(rows or []))]}
    report.write(run.dir, "billing", "Billing check for %s" % name, [("Verdict", verdicts), ("Rows", rows or [], "details")],
                 summary=card, meta=["resource group %s" % rg])
    _out(args, verdicts, "\n".join("%s: Red Hat meter %s (%.2f)" % (v["vm"], "BILLED" if v["billed"] else "none", v["red_hat_cost"]) for v in verdicts))
    return 0


def _retire_refusal(run):
    """Why the recorded state forbids retiring the source, or None."""
    steps = run.state["steps"]
    if not steps:
        return "no cutover is recorded for this VM"
    plan = run.get("plan")
    names = [p["name"] for p in plan] if plan else list(steps)
    if "health" not in names:
        return "the recorded cutover has no health step"
    open_ = ["%s (%s)" % (n, steps.get(n, {}).get("status", "not run")) for n in names
             if steps.get(n, {}).get("status") != "done"]
    if open_:
        return "the cutover is not complete: %s" % ", ".join(open_)
    return None


def _plan_service_ips(run):
    """The IPs the cutover moved to the target (the recorded ip-service-target steps, one per
    IP configuration), not whatever facts say now: a later `assess --force` overwrites facts
    with the source's current (post-cutover) state, where its NIC legitimately shows the park IP again."""
    is_svc = lambda n: n == "ip-service-target" or n.startswith("ip-service-target:")
    plan = run.get("plan")
    if plan:
        return [p["args"]["ip"] for p in plan if is_svc(p["name"])]
    # legacy run recorded before the plan was persisted
    return [s["args"]["ip"] for n, s in run.state["steps"].items() if is_svc(n) and s.get("args")]


def cmd_retire(args, az, run, rg, name, confirm):
    reason = _retire_refusal(run)
    if reason:
        print("retire-source refused: %s" % reason, file=sys.stderr)
        return 1
    a = run.get("assessment")
    # direct-IP path: the service IP moved to the target, the source must not hold it any more
    service_ips = _plan_service_ips(run) if a["path"] == "direct-ip" else []
    ok_ = retire.retire(az, rg, name, confirm, service_ip=service_ips)
    _out(args, {"ok": ok_, "vm": name}, "retired %s" % name if ok_ else "retire-source refused or incomplete for %s" % name)
    return 0 if ok_ else 1


COMMANDS = {"assess": cmd_assess, "create-target": cmd_create_target, "compare": cmd_compare,
            "prepare": cmd_prepare, "cutover": cmd_cutover, "rollback": cmd_rollback,
            "billing": cmd_billing, "retire-source": cmd_retire}
