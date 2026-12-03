# End-to-end test bench

`tests/e2e/bench.sh` drives the real CLI against Azure. Each scenario runs `assess`, `create-target`, `compare`, `prepare`, `cutover`, then `rollback`. A client VM in the same subnet polls the service once per second, and the script prints the longest outage it saw.

## Quickstart

1. Log in with `az login` on an account that can create VMs, disks, NICs, load balancers and Application Gateways in a resource group.
2. Create the source and the client (RHEL PAYG, data disk, httpd serving `/data/www`):
   `RG=my-bench-rg tests/e2e/bench.sh setup`
3. Run the scenarios:
   `RG=my-bench-rg tests/e2e/bench.sh direct-ip`, then `lb`, then `appgw`
4. Delete everything the bench created: `RG=my-bench-rg tests/e2e/bench.sh cleanup`

Results appear as `RESULT <scenario> cutover|rollback downtime: N s` lines. The reports are under `runs-e2e/<scenario>/`.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `SRC` | `e2e-src` | Source VM (RHEL PAYG) |
| `CLIENT` | `e2e-client` | Probe VM in the same subnet |
| `ADOPT` | empty | Existing MLS VM used as target (`create-target --adopt`); empty means create one from the catalogue (requires the offer terms) |
| `PARK` / `SRC_PARK` | `10.0.0.41` / `10.0.0.40` | Parking IPs of a created target and of the source |
| `SVC_IP` | `10.0.0.50` | Service IP of the source (direct-IP path) |
| `LB_IP` | `10.0.0.60` | Front-end IP of the internal load balancer |
| `AGW_PREFIX` / `AGW_IP` | `10.0.1.0/24` / `10.0.1.10` | Application Gateway subnet and private front end |
| `VNET`, `SNET`, `LOC`, `KEY`, `RHEL_URN` | | Network, region, SSH key, source image |

The load balancer and the Application Gateway are created at the start of their scenario and deleted at the end. An Application Gateway v2 is billed by the hour, about 0.25 EUR/h at the time of writing.

The Application Gateway v2 needs a public front-end IP even when clients use the private one. The bench creates a Standard public IP `e2e-agw-pip` for it and deletes it afterwards.

## Measured downtimes

Bench of 2026-12-03, France Central, Standard_D2s_v5 VMs, 8 GB StandardSSD data disk.
- Source: RHEL 9.9 PAYG (`RedHat:RHEL:9-lvm-gen2`), with httpd serving the data disk.
- Target: SUSE Liberty Linux 9.6 VM built from the BYOI VHD and adopted with `--adopt`, because the offer terms could not be accepted with the bench account.
- Outage measured from a client VM, by HTTP status (anything other than 200 counts as down), once per second.

Final run on the released code:

| Scenario | Cutover downtime | Rollback downtime | Tool run (cutover / rollback) |
|---|---|---|---|
| direct-ip | 119 s | 80 s | 172 s / 168 s |
| lb (internal Standard Load Balancer) | 70 s | 57 s | 160 s / 126 s |
| appgw (Application Gateway v2, backends by IP) | 100 s | 108 s | 217 s / 213 s |

The tool run is longer than the outage: it includes stopping the target services and joining the pools before the source stops, and the health check after the service is back. Earlier runs during development measured direct-ip at 83 to 113 s and lb at 58 to 98 s; the spread comes mostly from `run-command` latency (about 30 s per call) and, on the Application Gateway, from its default probe (30 s interval).

Not covered by the bench yet: `create-target` from the catalogue image (needs the offer terms accepted on the subscription), and `billing` / `retire-source` on a real source.

## Findings from the bench

- Unmounting every non-root fstab entry failed on `/var`. RHEL Azure images keep `/var`, `/usr`, `/home` and `/tmp` on LVM in the OS disk. Mount steps now act only on the devices behind the moved LUNs.
- Replaying every unit enabled on the RHEL image (multipathd, tuned, nm-cloud-setup...) was noise. Only units from packages added after deployment, or without a package, are enabled; the others are listed for review.
- A cutover interrupted halfway (on the unmount above) was rolled back with `payg2mls rollback` and the service came back on the source.
- The first load balancer runs took 197 s: one `run-command` per guest action, and the target joined the pool only after starting. Merging guest actions and joining the pools first (services stopped) brought it to about 60 s.
- An Application Gateway created with both a public and a private front end puts its default listener on the public one; the bench moves it to the private front end. While its backends are down it answers 502 pages, so the probe judges by status code, not by body.
- When the health check failed (unreachable front end), the cutover stopped and the rollback restored the source, as designed.
- `payg2mls doctor --vm <rg>/<source>` run against the bench (2026-12-03): rights all allowed for a Contributor scoped to the resource group, offer terms unreadable for that account (so `create-target` from the catalogue reported as unavailable, as it really is there), deallocated source reported with the `az vm start` fix.
- `payg2mls ui` checked live on the bench (2026-12-03): resource group view, environment check and assessment of the source through the page, same results and reports as the CLI.
