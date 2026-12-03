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

### Several NICs and IP configurations (2026-12-03)

`setup-multi` then `multi`: source RHEL 9 with a primary NIC holding two addresses (10.0.0.70, 10.0.0.71) and a second NIC in another subnet (10.0.2.70), httpd on a data disk, `docs/examples/guest-multi-ip.sh` applied. The target is created by `create_target` itself (same layout: two NICs, three IP configurations, NSG and accelerated networking copied) from a plan-less RHEL image, since the bench cannot accept the MLS offer terms; the scenario then applies on the target what the compare report lists for manual review (the httpd configuration of the bench application).

| Scenario | Cutover downtime | Rollback downtime | Tool run (cutover / rollback) |
|---|---|---|---|
| multi (direct-ip, 2 NICs, 3 IP configurations) | 247 s | 296 s | 358 s / 361 s |
| multi, `add-nic-a` then `ORDER=1` (3 NICs, 4 IP configurations, Azure order differs from name order) | 197 s | 278 s | 309 s / 343 s |

- Every address answered from the client exactly as on the source before the cutover, after it and after the rollback (the address of the second NIC does not answer from the first subnet on either VM: guest routing, see azure-behaviours.md).
- Each address kept its guest interface name: eth0 = 10.0.0.70, 10.0.0.71 and eth1 = 10.0.2.70 on the source before, on the target after the cutover.
- With a third NIC `mn-src-a-nic` placed after `mn-src-nic1` in the VM list (so before it by name): the guest names them in the Azure order (eth1 = nic1, eth2 = a-nic), the target's extra NICs come up in the order the tool adds them, and after the cutover eth1 = 10.0.2.70 and eth2 = 10.0.2.80 on the target as on the source. Pairing by name would have put 10.0.2.80 on eth1. D2s_v5 and D4s_v5 accept two NICs only; the scenario resizes the source to D8s_v5.
- The first run stopped at the parking step of the second NIC on `SecondaryNetworkInterfaceInUseCannotChangePrivateIPAddress`; its rollback restored the source. Both VMs are now deallocated around the address changes, hence the longer outage. A second run was refused by the health check because the bench application's httpd configuration, listed for manual review, had not been ported to the target; again rolled back automatically.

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
