# Azure behaviours that shape the procedure

Each behaviour below was observed on a test bench (France Central, December 2026). payg2mls encodes them; this page explains why the tool does what it does.

## The Red Hat software meter follows the source image

A VM deployed from a Red Hat PAYG Marketplace image (`RedHat:RHEL:*`) carries a Red Hat software meter ("Virtual Machines Licenses / Red Hat Enterprise Linux"). The VM keeps `storageProfile.imageReference` `RedHat/RHEL/...` in ARM and in the instance metadata service for its whole life, whatever runs inside.

- Converting the guest OS in place does not change it.
- Swapping the OS disk (`az vm update --os-disk`) for a disk without a plan is accepted, but the VM keeps its Red Hat identity (verified 2026-12-02).

The only way to stop the meter is to run the workload on another VM and delete the source. That is the blue/green path payg2mls automates.

## `licenseType=SLES_BYOS` is ignored on a RHEL-origin VM

The API accepts `SLES_BYOS` on a VM deployed from a RHEL image, and billing ignores it: the Red Hat meter stays. The Microsoft Azure Hybrid Benefit FAQ states that a license type from another distribution has no billing effect, and customer tests confirmed it.

`RHEL_BYOS` does stop the meter, but it declares a Red Hat Cloud Access subscription for the VM. payg2mls never sets or changes `licenseType`.

## An OS disk with a Marketplace plan cannot be swapped in

An OS disk created from the MLS catalogue image carries the image's Marketplace plan. Attaching it to the existing VM fails:

```
VMMarketplaceInvalidInput ... requires Plan information
```

So the target has to be a new VM deployed from the catalogue image.

## The MLS offer terms must be accepted once per subscription

Deploying `susellc:suse-mls-<N>-byos:gen2` on a subscription where nobody has accepted the offer terms fails:

```
ResourcePurchaseValidationFailed ... You have not accepted the legal terms on this subscription ... publisher='susellc' offer = 'suse-mls-9-byos', sku = 'gen2'
```

Accepting the terms requires the `Microsoft.MarketplaceOrdering/*` permissions, which a Contributor scoped to a resource group usually lacks. Someone with rights on the subscription runs this once:

```
az vm image terms accept --urn susellc:suse-mls-9-byos:gen2:latest
```

Alternatively, an MLS VM created by the customer's own process can be used with `create-target --adopt NAME`.

## Changing the private IP of a running VM reboots it

`az network nic ip-config update --private-ip-address` on the NIC of a running VM restarts the VM. The direct-IP cutover relies on it: the target takes the service IP and reboots. Its data disk mounts and services must therefore come back on their own. `prepare` writes fstab entries by UUID with `nofail` and enables the units.

## Setting `Dynamic` does not free a private IP

Switching an IP configuration from `Static` to `Dynamic` keeps the current address. The address is freed only when another address is assigned. Assigning it to another NIC meanwhile fails with `PrivateIPAddressIsAllocated`. So the source first gets a parking static IP (`--park-ip`).

## `run-command` output is truncated at about 4 KB

`az vm run-command invoke` returns at most about 4 KB of output. The guest inventory is larger, so it goes through a temporary blob: the guest uploads it with a short-lived SAS URL, then payg2mls downloads it. The staging storage account carries the tag `purpose=payg2mls`, is created after confirmation, and can be deleted after the migration.

## `run-command` succeeds whatever the script's exit code

`az vm run-command invoke` reports `ProvisioningState/succeeded` even when the script exits with a non-zero code; only the captured output tells. payg2mls wraps every guest script with `set -e` and ERR/EXIT traps that print a failure marker, and treats the marker as a failed step. Each call also costs about 30 seconds, which is why stop and unmount, and mount and start, run in one call each.

## MLS BYOS images have no repositories until registered, and may lack `tar`

A freshly deployed MLS BYOS VM has no package repositories until it is registered to SUSE Customer Center, SUSE Multi-Linux Manager or RMT. `create-target --register-script` runs the customer's registration script inside the target.

Some images do not ship `tar`. The inventory script installs it when it is missing.

## A VM created by attaching an existing OS disk is not provisioned

A VM created with `--attach-os-disk` skips provisioning: the hostname stays `localhost` and no admin account is created. It still works with `run-command`. This matters only for test benches built from a VHD.

## firewalld openings must be replicated

A RHEL source often has `firewall-cmd --add-service=http` and similar openings. The target starts with the defaults. `compare` lists the missing openings, and `prepare` replays them.

## azure-cli 2.91 can crash on error bodies

With some `requests` versions, `az vm create` fails with `RuntimeError: The content for this response was already consumed` instead of printing the ARM error. To see the real message, send the same request with `az rest` or read the deployment's error in the portal.
