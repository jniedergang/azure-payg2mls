# Changelog

## 0.1.0 (2026-12-03)

First release. Moves an Azure VM deployed from a Red Hat PAYG Marketplace image to a new SUSE Multi-Linux Support BYOS VM, blue/green.

- Commands: `doctor`, `assess`, `create-target` (or `--adopt`), `compare`, `prepare`, `cutover`, `rollback`, `retire-source`, `billing`, and the local web assistant `ui`.
- Cutover paths: direct private IP, load balancer, Application Gateway, NAT rules; several NICs and IP configurations, each address kept on the same guest interface.
- Assessment checks in the guest that the SUSE repositories answer and the system is registered; `compare` also lists software outside packages and interface name bindings.
- Offline installation: single-file `.pyz` and wheel, no Python dependency; health checks to private addresses bypass the proxy; `doctor` recognises an unreachable Azure (proxy, TLS inspection).

Tested end to end on Azure for assess, compare, prepare, cutover and rollback (measured outages in docs/e2e.md). `create-target` from the Marketplace catalogue, `retire-source` and `billing` have unit tests but no live run yet.
