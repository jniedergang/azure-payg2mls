#!/bin/bash
# Bring up every Azure IP configuration inside an EL guest (RHEL, SUSE Liberty Linux, MLS).
# Azure only gives the primary address of each NIC by DHCP: secondary IP configurations
# must be configured in the guest. nm-cloud-setup reads them from the instance metadata and
# adds them, with policy routing so that replies leave through the NIC that owns the address.
# Run as root on the target before the cutover (for example as --register-script), and on
# the source if it was configured by hand.
set -e
rpm -q NetworkManager-cloud-setup >/dev/null || dnf -q -y install NetworkManager-cloud-setup
mkdir -p /etc/systemd/system/nm-cloud-setup.service.d
printf '[Service]\nEnvironment=NM_CLOUD_SETUP_AZURE=yes\n' > /etc/systemd/system/nm-cloud-setup.service.d/azure.conf
# A NIC attached after the first boot may have no NetworkManager profile: give it a DHCP one.
# Only "disconnected" devices: accelerated networking VFs are "unmanaged" and must stay so.
for dev in $(nmcli -g DEVICE,TYPE,STATE device | awk -F: '$2=="ethernet" && $3=="disconnected"{print $1}'); do
  nmcli -w 30 connection add type ethernet ifname "$dev" con-name "cloud-$dev" ipv4.method auto >/dev/null
done
systemctl daemon-reload
systemctl enable --now nm-cloud-setup.timer
systemctl start nm-cloud-setup.service
ip -4 -br addr show
