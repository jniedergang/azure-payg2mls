# payg2mls: design

Date: 2026-12-02. Status: approved; v1 implemented and run end to end on Azure (2026-12-03). Sections below describe the implemented behaviour.

## Problem

An Azure VM deployed from a Red Hat-published RHEL pay-as-you-go (PAYG) Marketplace image carries a Red Hat software meter. Converting the guest OS to SUSE Multi-Linux Support (MLS, formerly SUSE Liberty Linux) does not stop that meter:

- Azure ties the meter to the OS disk, not to the running OS. The VM keeps `imageReference RedHat/RHEL/...` in ARM and in the instance metadata service (IMDS) even after an OS disk swap, but Cost Management stops billing the Red Hat meter once the OS disk is swapped for a disk without a Marketplace plan (measured on a test bench over a full day, 2026-12-02 and 03). A disk copied from the RHEL disk keeps the meter: the entitlement follows the disk and its copies.
- `licenseType=SLES_BYOS` on a RHEL-origin VM is accepted by the API and ignored for billing (Microsoft AHB FAQ, confirmed by customer tests).
- `licenseType=RHEL_BYOS` stops the meter, but it declares a Red Hat Cloud Access subscription. No agreement allows using it for a VM that runs MLS.
- Swapping in an OS disk created from the MLS catalogue image is rejected (`VMMarketplaceInvalidInput ... requires Plan information`), because that image carries a Marketplace plan.

The path payg2mls v1 automates is to run the workload on a new VM deployed from the MLS BYOS catalogue image (`susellc:suse-mls-{8,9,10}-byos:gen2`) and move the data and the network identity to it (blue/green). A disk-swap mode (keep the VM, swap its OS disk for a prepared disk built from an image without a plan) is planned. A test bench measured 95 s to 139 s of client-visible downtime for a single VM with a static private IP.

payg2mls makes that path repeatable, safe and documented.

## Goals

- Assess a RHEL PAYG VM and produce a readable report: eligibility, billing status, what moves, what blocks, estimated downtime.
- Create the MLS target VM, compare it to the source and replay the safe configuration items.
- Run the cutover and the rollback step by step, with confirmation, journal and resumable state.
- Check billing afterwards and retire the source VM, which is what actually stops the Red Hat meter.

## Non-goals (v1)

- Pacemaker / HA clusters, including SAP HANA: detected and reported as blocking, no automation. MLS HA needs the separately subscribed High Availability extension (`SLL-9-HA-Updates`); the MLS 9.6 DVD ships neither pacemaker nor corosync.
- Data stored on the OS disk: detected, reported with a suggested rsync plan, not automated.
- Touching `licenseType` in any way.
- In-place OS conversion (the target is a fresh catalogue VM).

## Users and environment

Cloud or Linux administrators (customer, integrator) on an admin workstation or Azure Cloud Shell, with `az` CLI logged in. Required rights on the resource groups involved: VM, disk, network interface, load balancer and Application Gateway write; Cost Management read for `billing`; Marketplace terms acceptance on the subscription for the MLS offer (one-time, can be done by someone else).

## Commands

All commands take `--vm <resource-group>/<name>` (the source) and work inside a run directory `runs/<subscription>/<rg>/<vm>/` holding `state.json`, `journal.log` and the reports.

| Command | Effect | Writes to Azure |
|---|---|---|
| `assess` | Collect facts and the guest inventory, write `assess.html` and `assess.json` | No |
| `create-target` | Create the MLS VM (same size, zone, subnet, security type, NIC security group, application security groups, accelerated networking) on a parking IP, then run the customer registration script inside it (SUMA/RMT); or `--adopt` an MLS VM created elsewhere in the same subnet | Yes, after confirmation |
| `compare` | Inventory source and target, write `compare.html` / `.json`: packages, accounts, units, files, mounts, ports, firewall, cron, sysctl, and what a package list does not show (files no package owns under `/opt`, `/srv`, `/usr/local` on the OS disk, pip modules, containers, SELinux mode and local customizations, trusted CA anchors, packages from vendors other than Red Hat) | No |
| `prepare` | Replay safe items on the target: packages added after first boot, local users and groups with the same UID/GID (clashes go to manual review), crontabs, sysctl drop-ins, firewalld openings, units shipped by added packages or by no package, the source fstab entries of the data disks with `nofail` added. Modified `/etc` files and image-default units are listed for review, never copied | Guest only, after confirmation |
| `cutover` | Pre-checks, then the move (see Cutover), with a health check and timings | Yes, each step confirmed (`--yes` to run unattended) |
| `rollback` | Reverse of the recorded cutover steps | Yes, confirmed |
| `billing` | Query Cost Management for the source and target resources since a date; report whether a Red Hat software meter is still present | No |
| `retire-source` | Only after a complete recorded cutover, with the source out of every pool and off the service IP: deallocate, then delete the source VM, its OS disk and NICs; refuses while data disks are still attached | Yes, confirmed twice |

Global options: `--subscription`, `--run-dir`, `--yes`, `--dry-run` (prints every `az` call that would run, writes nothing), `--json` (machine output on stdout).

## Assessment content

- Source image: publisher, offer, SKU, version, plan, `licenseType`. Verdict: RHEL PAYG (meter expected), RHEL BYOS, custom image, other.
- Guest: EL major/minor version (maps to MLS 8, 9 or 10), kernel, inventory summary.
- Target offer: `susellc:suse-mls-<major>-byos:gen2` latest version, Marketplace terms status when readable.
- VM: size, generation, security type (Standard / Trusted Launch, Secure Boot, vTPM), availability zone or set, extensions, managed identity, boot diagnostics, tags.
- Disks: OS disk, data disks with LUN, caching, size, SKU; warning when application directories (`/opt`, `/srv`, `/home`, databases) live on the OS disk.
- Network: NICs, IP configurations (static or dynamic), public IP, NSG, ASGs, accelerated networking, load balancer backend pools and inbound NAT rules, Application Gateway backend pools (by NIC IP configuration or by IP address).
- Blockers: Pacemaker detected (packages or running cluster), unsupported EL version, data on OS disk without a plan, backend pool membership that cannot be reproduced on the target NIC. A source that is not a Red Hat PAYG image is reported (no meter to stop) but not blocked.
- Estimated downtime: front-end path (pool switch, seconds) or direct IP path (IP move plus reboot, about 2 to 3 minutes), plus the application stop/start time declared by the user.

## Repository check

`assess` and `doctor --vm` run a read-only check in the source (`payg2mls/repos.py`): enabled repositories and whether each one answers (`dnf makecache` per repository, so SUSE Manager tokens and proxies are exercised as they really are), whether one of them is a SUSE Liberty Linux / MLS repository for the source EL version, the registration (SUSE Manager agent and channel file, or SUSEConnect), and which packages added on the source no enabled repository provides. The source is already converted and sits in the subnet the target uses (path B even keeps its NIC, IP and NSG): what it reaches now, the new system will reach. Findings are warnings: the billing stops without repositories, but the new system could not be prepared nor patched.

## Cutover

Two paths, chosen from the assessment:

1. Behind a load balancer or Application Gateway (clients use the front-end IP): stop the services on the target, add the target to the same backend pools (by NIC or by IP), stop the application on the source, move data disks, mount and start on the target, move NAT rules, wait for the health check, remove the source from the pools last (a pool is never left empty). No IP change, no reboot.
2. Direct private IP (no front end): stop the application, unmount, detach data disks, attach them to the target with the same LUNs, set a parking static IP on the source, set the service IP on the target, then activate volume groups, mount, verify every data mount point and restart the services. Azure reboots a running VM when its private IP changes; `prepare` writes the fstab entries with `nofail` and enables the units so the target comes up by itself.

Public IP attached to the source NIC: disassociated from the source and associated with the target in both paths.

Several NICs or IP configurations: the target is built with the same layout (`create-target` creates the extra IP configurations and NICs, then adds the NICs to the deallocated VM; `--adopt` requires the same counts and subnets). Source and target IP configurations are paired in a canonical order: primary NIC first, then the other NICs in the order of the VM's NIC list, which is the order the guest names them (eth1, eth2...), and the target is built in the same order; in each NIC, primary IP configuration first, then by name. Azure refuses to change the address of a secondary NIC while the VM runs (`SecondaryNetworkInterfaceInUseCannotChangePrivateIPAddress`): with several NICs, the direct-IP path deallocates both VMs around the address changes, then starts the target. Each pair is moved like the single case: on the direct-IP path every source address is parked (`--park-ip` lists one address per pair) and given to its target configuration; on the front-end path every pool membership and NAT rule follows its pair, and an Application Gateway pool by IP is mapped from the source address to the paired target address. An IP configuration in no pool is not moved on the front-end path (warned by the assessment). Step names get a `:<nic>/<ipconfig>` suffix when there is more than one pair. Guest side, secondary addresses need `nm-cloud-setup` or a static configuration (warned; `docs/examples/guest-multi-ip.sh`).

The full step list is saved in `state.json` when the cutover starts, and every step is recorded before and after it runs (`pending`, `done`, `failed`, `undoing`, `undone`), with the Azure resource IDs involved, so that `cutover` resumes and `rollback` reverses exactly what was done, even after an interruption. Step handlers check the live state and skip writes already applied. Guest mount and unmount steps act only on the devices behind the moved LUNs.

Health check: TCP port or HTTP URL given by the user (`--check tcp:10.0.0.50:443`, `--check http://10.0.0.50/health`), validated when the command starts and required unless `--no-check` is given; polled from the admin workstation or, when the address is private, from a VM in the same network through `run-command`. `rollback` runs it against the source afterwards.

## Known Azure behaviours the tool encodes

- Changing the private IP of a running VM reboots it.
- Setting an IP configuration to `Dynamic` keeps the current address; the address is freed only by assigning another one (parking IP).
- `az vm run-command invoke` truncates output at about 4 KB; larger results go through a temporary blob with a short-lived SAS.
- MLS BYOS images have no repositories until registered; `tar` is missing from some images and is installed before use.
- An OS disk with a Marketplace plan cannot be attached to a VM without the same plan.

## Architecture

Python 3.9+ standard library only. Package `payg2mls/`:

- `cli.py`: argument parsing, confirmation prompts, exit codes.
- `azure.py`: one `Az` class that runs `az ... -o json` through an injectable runner; the only place that spawns processes.
- `facts.py`: builds the assessment model from `Az` calls (pure functions over JSON).
- `guest.py`: runs scripts inside VMs (`run-command`, blob transfer for large output).
- `inventory/sll-rebuild-inventory.sh`: the proven in-guest inventory (collect/compare), shipped as package data.
- `plan.py`: decides the cutover path and the ordered steps from the facts.
- `steps.py`: one function per step, each idempotent and reversible.
- `state.py`: run directory, `state.json`, journal.
- `report.py`: HTML (self-contained, no external assets) and JSON reports.
- `billing.py`: Cost Management query and verdict.

## Error handling

- Pre-checks fail closed: any blocker stops `create-target` and `cutover` with an explanation and the report section to read.
- A failed step leaves the state at `failed` with the `az` error; the next run proposes resume or rollback.
- No secret is written to reports or journals; SAS tokens are masked.

## Testing

- Unit tests (`unittest`): a fake runner replays recorded `az` JSON responses, including the bench failures (`VMMarketplaceInvalidInput`, `PrivateIPAddressIsAllocated`, `MarketplacePurchaseEligibilityFailed`). Planning, step ordering, resume and rollback are tested without Azure.
- Inventory tests: the existing fixture tests of the compare mode and of unowned-file detection.
- End-to-end on a dedicated Azure resource group: RHEL PAYG source with a data disk and an HTTP application, (a) direct IP path, (b) internal Standard Load Balancer path, (c) Application Gateway path; downtime measured by a client VM; then `rollback`; then `billing` after 24 to 48 hours. Test resources are tagged and removed by a cleanup command.

## Environment check: `payg2mls doctor`

Most failures on a new site come from the environment, not from the tool: `az` missing or not logged in, wrong subscription, unregistered resource providers, missing rights, offer terms not accepted. `payg2mls doctor [--rg RG] [--vm RG/NAME]` checks them in order, before any migration.

| Check | How (read-only) | Help when it fails |
|---|---|---|
| Python >= 3.9 | `sys.version_info` | install link |
| `az` present and its version | `az version` | install link; warns on 2.91 (unreadable error bodies, read them with `az rest`) |
| Logged in | `az account show` | offers to run `az login` |
| Subscription | `az account list` | offers to pick another one (`az account set`) |
| Resource providers | Compute, Network, Storage, MarketplaceOrdering, CostManagement | offers `az provider register` |
| Effective rights (`--rg`, `--vm`) | `Microsoft.Authorization/permissions` on the resource group, compared to the actions each command needs; with `--vm`, also the network actions on the resource groups of the subnet, NSG, load balancers, Application Gateways and public IPs the VM uses | lists the commands that will fail, the missing actions, and the roles to request |
| MLS offer terms (8, 9, 10) | `az vm image terms show` | prints the command for a subscription administrator, or suggests `create-target --adopt`; never accepts the terms itself (a contractual commitment for the subscription) |
| Guest reachable (`--vm`) | power state, then `echo` through `run-command` | VM stopped, or VM agent not ready |

Interactive by default: each check prints OK, WARN, FAIL or SKIP with one line of explanation; a failure shows its fix and offers to apply it when the tool can (login, subscription, provider registration), always after confirmation. `--non-interactive` never prompts. Exit code 0 when nothing failed, 1 otherwise. It ends with the list of commands that will work and writes `doctor.html`/`.json` in the run directory.

## Web assistant (v1.1, after the CLI is proven end to end)

`payg2mls ui [--port 8765]` starts a local web assistant (standard library `http.server`, bound to 127.0.0.1, random session token in the URL) on top of the same engine as the CLI; the CLI stays the reference for automation. Usable from Azure Cloud Shell through Web preview.

- Resource group view: VMs with their image verdict, cutover path and blockers, one line each; details open in a panel.
- Assessment and compare reports rendered in place, sections collapsed by default.
- Cutover and rollback as a step list: each step shows its Azure call, a Confirm button, live status and elapsed time; the measured downtime is shown when the health check recovers.
- Same run directory and `state.json` as the CLI: a migration started in one can be resumed in the other.
- Tests: handler unit tests with the fake runner, and a browser-driven end-to-end test on the bench.

Built (December 2026): `payg2mls/ui/` (`jobs.py` runs one CLI command at a time in a worker thread, its confirmations and questions answered from the page; `server.py` serves the page and a small JSON API; `index.html` is the single page, vanilla JS, no external asset). Security: 127.0.0.1 only, session token on every request (header, or `t=` for the first load and report frames, then removed from the address bar), no cookies, commands from an allow-list, report names validated inside the run directory. Tested by unit tests on the job runner and the API, a Playwright smoke test on fictional data, and a live check on the bench (environment check and assessment through the page).

## Publication

- Published on GitHub once the end-to-end tests pass.
- Apache-2.0. README in English starting with a Quickstart; states that the tool is not an official SUSE product and that it never changes `licenseType`.
- No customer name, data or identifiers in the repository.
