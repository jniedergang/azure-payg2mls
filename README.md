# payg2mls

Move an Azure VM deployed from a Red Hat PAYG Marketplace image to a new SUSE Multi-Linux Support (MLS) BYOS VM, blue/green, with reports, confirmed steps and rollback.

Azure bills the Red Hat software meter of a PAYG VM for its OS disk. Converting the OS in place does not stop it, and neither does setting `SLES_BYOS`. payg2mls moves the workload to a VM deployed from the MLS catalogue image, then the source VM is deleted. Swapping the OS disk of the existing VM for a new disk built from an image without a Marketplace plan also stops the meter on our bench, while a copy of the RHEL disk keeps it (see [docs/azure-behaviours.md](docs/azure-behaviours.md)). payg2mls never changes `licenseType`.

Not an official SUSE product.

## Quickstart

1. Requirements: Python 3.9+ and the `az` CLI, logged in (`az login`). Accept the MLS offer terms once on the subscription (needs subscription-level rights):
   `az vm image terms accept --urn susellc:suse-mls-9-byos:gen2:latest`
2. Install: `pip install git+https://github.com/jniedergang/azure-payg2mls`, then check the environment:
   `payg2mls doctor --vm my-rg/my-vm`
   (tools, Azure session, subscription, resource providers, rights on every resource group involved, offer terms, run-command; offers to fix what it can, and tells who to ask for the rest)
   No internet access on this host? Take the single-file `payg2mls-<version>.pyz` from the [releases](https://github.com/jniedergang/azure-payg2mls/releases) and run it with `python3`: see [docs/offline-install.md](docs/offline-install.md).
3. Assess: `payg2mls assess --vm my-rg/my-vm`, then open `runs/<subscription>/my-rg/my-vm/assess.html`
   (no change to the VM configuration; it runs a read-only inventory script inside the guest through `run-command`, which may install `tar`)
4. Build the target: `payg2mls create-target --vm my-rg/my-vm --park-ip 10.0.0.41 --register-script ./register.sh`
   (or `--adopt my-mls-vm` to use an MLS VM you created yourself in the same subnet)
5. Align it: `payg2mls compare --vm my-rg/my-vm`, then `payg2mls prepare --vm my-rg/my-vm`
6. Switch: `payg2mls cutover --vm my-rg/my-vm --services myapp --park-ip 10.0.0.40 --check http://10.0.0.50/health --probe-vm my-client-vm`
   (`--check` is required, or `--no-check` explicitly; the probe VM must be in the same resource group and network)
7. Undo if needed: `payg2mls rollback --vm my-rg/my-vm --check http://10.0.0.50/health --probe-vm my-client-vm`
8. After validation: `payg2mls retire-source --vm my-rg/my-vm`, then a day or two later `payg2mls billing --vm my-rg/my-vm --since <date>`

Prefer a browser? `payg2mls ui` opens the same steps in a local web assistant (see [Web assistant](#web-assistant)).

Add `--dry-run` to any command to print the Azure calls without running them; a dry run writes nothing to Azure and leaves the run state untouched.

## How it works

Each command works in a private run directory `runs/<subscription>/<resource-group>/<vm>/` holding `state.json`, `journal.log` and the HTML/JSON reports. The cutover plan is saved there when the cutover starts, and every step is recorded before and after it runs, so an interrupted cutover (even by Ctrl-C) can be resumed or rolled back exactly. Once cutover steps exist, `assess` and `create-target` refuse to run again unless `--force` is given.

| Command | Effect | Writes to Azure |
|---|---|---|
| `ui` | Local web assistant on 127.0.0.1: environment check, resource group view, every command above with its confirmations in the page, reports in place | Same as the command you start from the page |
| `doctor` | Checks Python, `az`, login, subscription, resource providers, effective rights per command, MLS offer terms and run-command; interactive fixes after confirmation (`--non-interactive` for scripts); `doctor.html`/`.json` | Only the fixes you confirm (login, subscription, provider registration); never accepts the offer terms |
| `assess` | Azure facts and guest inventory, `assess.html`/`.json`: verdict, blockers, cutover path, NSG/ASG, estimated downtime, and a check in the source that the SUSE Liberty Linux / MLS repositories are enabled, answer, match the EL version and provide the packages the source added, and that the system is registered (also in `doctor --vm`) | Staging storage account only, after confirmation |
| `create-target` | MLS VM with the same size, zone, subnet, NIC security group, application security groups and accelerated networking, on a parking IP, then the registration script; or `--adopt` an existing one (differences reported) | Yes, confirmed |
| `compare` | Inventories source and target (packages, accounts, services, files, plus software outside packages: `/opt` and `/usr/local` files, pip modules, containers, SELinux customizations, CA certificates, third-party vendors), `compare.html`/`.json` | Staging only |
| `prepare` | Replays on the target: packages added after deployment, local users and groups (same UID/GID), crontabs, sysctl, firewalld openings, enabled units, fstab entries by UUID with `nofail`. `/etc` files are listed for review, never copied | Guest only, confirmed |
| `cutover` | Moves data disks, then the service IP (direct-IP path) or the load balancer / Application Gateway membership (front-end path), and the public IP; waits for the health check | Yes, each step confirmed |
| `rollback` | Reverses the recorded cutover steps, then runs the health check against the source | Yes, confirmed |
| `billing` | Cost Management rows for the resource group; tells whether a Red Hat meter is still billed for a VM | No |
| `retire-source` | Only after a complete cutover with the source out of service: deallocates, then deletes the source VM, its OS disk and NIC | Yes, confirmed twice |

Two cutover paths, chosen by `assess`:

- **Front-end**: clients use a load balancer or Application Gateway. The target, services stopped, joins the backend pools before the source stops; the data disks move; the target starts and the probe picks it up; the source leaves the pools last. No IP change, no reboot. Without data disks the outage is the pool switch only.
- **Direct IP**: clients use the VM private IP. The source gets a parking IP and the target takes the service IP. Azure reboots a VM whose private IP changes, so the target must start its services and mount its disks on its own; `prepare` makes sure of that.

Measured on the end-to-end bench with one data disk: 1 to 2 minutes of client-visible outage on every path (see [docs/e2e.md](docs/e2e.md)).

```mermaid
flowchart LR
    Z[doctor] --> A[assess]
    A --> B[create-target<br/>or --adopt]
    B --> C[compare]
    C --> D[prepare]
    D --> E[cutover]
    E -->|health check fails<br/>or operator decides| F[rollback]
    E -->|validated| G[retire-source]
    G --> H[billing]
```

Front-end cutover, in the order the steps run (clients only lose service between "source stops" and "target starts"):

```mermaid
sequenceDiagram
    participant LB as Load balancer
    participant S as Source (RHEL PAYG)
    participant T as Target (MLS BYOS)
    T->>T: stop services
    T->>LB: join backend pool (probe still fails)
    S->>S: stop services, unmount data disks
    S-->>T: data disks detached, then attached
    T->>T: mount disks, start services
    LB->>T: probe passes, traffic flows
    Note over T: health check
    S->>LB: leave backend pool
```

## Reports

Every command writes a self-contained HTML page (no external assets, opens offline) and a JSON file with the raw values in the run directory. The screenshots below come from fictional data rendered by `docs/demo/make_reports.py`.

| Assessment | Blocked assessment |
|---|---|
| [![Assessment report](docs/images/report-assess.png)](docs/images/report-assess.png) | [![Blocked assessment](docs/images/report-assess-blocked.png)](docs/images/report-assess-blocked.png) |
| **Comparison of source and target** | **Cutover timeline** |
| [![Compare report](docs/images/report-compare.png)](docs/images/report-compare.png) | [![Cutover report](docs/images/report-cutover.png)](docs/images/report-cutover.png) |
| **Environment check (`doctor`)** | |
| [![Doctor report](docs/images/report-doctor.png)](docs/images/report-doctor.png) | |

ARM IDs are shortened to the resource name; hover to see the full ID. Raw sections are collapsed.

## Web assistant

`payg2mls ui` starts a local web server on 127.0.0.1 (port 8765 by default) and opens it in the browser. It runs the very same commands as the CLI, on the same run directory: a migration started in one can be resumed in the other.

- Environment check with its fixes, resource group view (source image, assessment, cutover progress per VM).
- Per-VM actions with their options; every Azure change asks for confirmation in a dialog that shows the step and its arguments.
- Cutover steps with status and timing, the estimated service interruption, the reports in place, the live output of the running command.

The URL carries a random session token: keep it private. Nothing listens beyond the local machine; in Azure Cloud Shell, use Web preview on the port. One command runs at a time.

| Migration of a VM | Confirming a step |
|---|---|
| [![Web assistant](docs/images/ui-vm.png)](docs/images/ui-vm.png) | [![Confirmation dialog](docs/images/ui-confirm.png)](docs/images/ui-confirm.png) |

## Several NICs or IP addresses

A VM with several NICs, or several IP configurations on a NIC, is migrated with the same layout. `create-target` gives the target the same NICs (subnet, NSG, accelerated networking) and IP configurations (subnet, application security groups); `--adopt` checks that the adopted VM has that layout. The cutover moves every address, public IP and pool membership to the matching target IP configuration. On the direct-IP path, `--park-ip` takes one parking address per IP configuration, comma-separated, in the order of the Network table of the assessment report (primary first). With several NICs the direct-IP path deallocates both VMs while the addresses change, so the outage is longer.

Azure gives only the primary address of each NIC by DHCP. Secondary IP configurations must be brought up inside the guest, on the target as on the source: [docs/examples/guest-multi-ip.sh](docs/examples/guest-multi-ip.sh) does it with `nm-cloud-setup` and can be passed as `--register-script`. The assessment warns about it.

## What it does not do (v1)

- Pacemaker clusters, including SAP HANA: detected and reported as blocking. MLS HA needs the High Availability extension subscription.
- Data stored on the OS disk: detected and reported, not moved.
- In-place OS conversion.

## Documentation

- [docs/azure-behaviours.md](docs/azure-behaviours.md): Azure behaviours that shape the procedure, with the exact error messages
- [docs/e2e.md](docs/e2e.md): end-to-end test bench and measured downtimes
- [docs/offline-install.md](docs/offline-install.md): installation on a host without internet access, proxy, endpoints to open, building a release
- [docs/design.md](docs/design.md): design and scope

## Tests

```
python3 -m unittest discover -s tests -t .
```

Unit tests replay recorded `az` responses through a fake runner; no Azure access is needed. The end-to-end scenarios (`tests/e2e/bench.sh`) need an Azure resource group and cost a few euros per run.

Release files: `scripts/release.sh` builds them, `tests/test_release.sh` installs and runs them in containers without network.

## License

Apache-2.0
