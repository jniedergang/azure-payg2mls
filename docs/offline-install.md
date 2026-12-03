# Offline installation

How to install and run payg2mls on an administration host that has no internet access: PyPI and GitHub are out of reach, while Azure itself is reachable, directly or through a proxy. payg2mls drives Azure through the `az` CLI, so a host cut off from Azure as well cannot run it.

payg2mls has no Python dependency (standard library only). Every release ships three files plus their checksums:

| File | Use |
|---|---|
| `payg2mls-<version>.pyz` | Single file, runs with `python3 payg2mls-<version>.pyz`: no pip, no virtual environment, nothing installed |
| `payg2mls-<version>-py3-none-any.whl` | Installs with `pip install --no-index`, gives the `payg2mls` command |
| `payg2mls-<version>.tar.gz` | Sources |
| `SHA256SUMS` | Checksums of the three files |

## Quickstart

1. On a machine with internet access, download `payg2mls-<version>.pyz` and `SHA256SUMS` from the [releases page](https://github.com/jniedergang/azure-payg2mls/releases), then check them:
   `sha256sum -c --ignore-missing SHA256SUMS`
2. Copy the `.pyz` file to the administration host by your usual transfer channel, then check that it runs:
   `python3 payg2mls-0.1.0.pyz --version`
3. If the host reaches Azure through a proxy, set it for this shell (see [Proxy](#proxy)):
   `export HTTPS_PROXY=http://proxy.example.com:3128 NO_PROXY=localhost,127.0.0.1,10.0.0.0/8`
4. Check the environment, then follow the README Quickstart from step 3, with `python3 payg2mls-0.1.0.pyz` in place of `payg2mls`:
   `python3 payg2mls-0.1.0.pyz doctor --vm my-rg/my-vm`

Prefer a `payg2mls` command? Install the wheel in a virtual environment instead of step 2:

```
python3 -m venv ~/payg2mls
~/payg2mls/bin/pip install --no-index --no-deps payg2mls-0.1.0-py3-none-any.whl
~/payg2mls/bin/payg2mls --version
```

## Python

Python 3.9 or later. If `python3 --version` shows an older one, install a newer interpreter from the host's own repositories (a local mirror or SUSE Manager channel serves them without internet access) and call it explicitly:

| Host | Package | Command |
|---|---|---|
| RHEL 8, SUSE Liberty Linux 8 | `python39` (or `python311`) | `python3.9 payg2mls-0.1.0.pyz` |
| RHEL 9 or 10, SUSE Liberty Linux 9 or 10 | default `python3` | `python3 payg2mls-0.1.0.pyz` |
| SLES 15 | `python311` | `python3.11 payg2mls-0.1.0.pyz` |

`doctor` reports the Python version it runs on.

## Azure CLI without internet access

Microsoft publishes the Azure CLI as RPM and DEB packages on `packages.microsoft.com`. On a connected machine running the same OS release as the administration host, add the Microsoft repository as the [Azure CLI documentation](https://learn.microsoft.com/cli/azure/install-azure-cli-linux) describes, then download the package with its missing dependencies:

```
dnf download --resolve --destdir azure-cli-rpms azure-cli
```

Copy the directory to the administration host and install it: `sudo dnf install ./azure-cli-rpms/*.rpm`. Then turn off the calls `az` would make to the internet on its own:

```
az config set core.collect_telemetry=false
az config set auto-upgrade.enable=no
```

Log in with `az login --use-device-code`: the code is entered in a browser on any other machine.

## What the host must reach

| Endpoint | Why |
|---|---|
| `login.microsoftonline.com` | `az login` and token renewal |
| `management.azure.com` | every Azure call (VMs, network, rights, run-command, Cost Management) |
| `<staging account>.blob.core.windows.net` | download of the guest inventories (`assess`, `compare`): the account is created in the VM's resource group and deleted afterwards |
| the health check address (`--check`) | only when the check runs from this host; with `--probe-vm`, it runs from a VM in the application's network |

The VMs themselves upload their inventory to the same staging account; nothing else on their side depends on the administration host's access.

## Proxy

`az` and payg2mls both read `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY` from the environment.

- Health checks (`--check http://...`) aimed at a private, loopback or link-local address never go through the proxy: the proxy leads to Azure, not to the application's network. A check aimed at a host name follows `NO_PROXY`: add the name, or the domain, if the proxy cannot reach it.
- A proxy that inspects TLS presents its own certificate: `az` then fails with `CERTIFICATE_VERIFY_FAILED`. Point `REQUESTS_CA_BUNDLE` at a PEM file that holds the corporate CA (appended to the system bundle).

When `az` cannot reach Azure, `doctor` says so instead of asking for `az login`, and gives these two settings.

## Nothing else is downloaded

- HTML reports are self-contained (no external fonts, scripts or images): they open on the host itself.
- `payg2mls ui` serves its page from the package, on 127.0.0.1, without any CDN.
- Inside the guest, the inventory may install `tar` with `dnf`, from the repositories the VM already uses.

## Building and checking a release

```
scripts/release.sh [REF]          # dist/: wheel, sdist, .pyz, SHA256SUMS (from git archive REF, no network)
tests/test_release.sh [REF]       # installs and runs them in containers started with --network none
```

`tests/test_release.sh` checks the checksums, that the container really has no network, the wheel installed with `--no-index`, `--version` from the wheel and from the `.pyz`, the package data read from inside the `.pyz` (guest inventory script, web page), and that `doctor` runs and reports the missing `az`. It runs on Python 3.9 and 3.12 by default (`IMAGES` to change them).
