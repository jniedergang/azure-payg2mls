#!/usr/bin/env bash
# payg2mls in-guest inventory collector. Read only. Usage: collect.sh <outdir>
set +e
export LC_ALL=C
out=${1:?outdir}; rm -rf "$out"; mkdir -p "$out"
( . /etc/os-release; echo "$PRETTY_NAME" > "$out/os-release"; echo "$VERSION_ID" > "$out/version-id" )
t0=$(stat -c %Y /etc/ssh/ssh_host_*_key 2>/dev/null | sort -n | head -1); echo "${t0:-0}" > "$out/first-boot"
rpm -qa --qf '%{NAME}\n' | grep -v '^gpg-pubkey$' | sort -u > "$out/packages"
rpm -qa --qf '%{INSTALLTIME} %{NAME}\n' | awk -v t="${t0:-0}" '$1>t+60{print $2}' | grep -v '^gpg-pubkey$' | sort -u > "$out/packages-added"
rpm -Va --nomtime --nodeps 2>/dev/null | awk '$2=="c"{print $3}' | sort -u > "$out/etc-modified"
find /etc -xdev -type f 2>/dev/null | sort > "$out/.etc-all"
LC_ALL=C rpm -qf --qf '' $(cat "$out/.etc-all") 2>/dev/null | sed -n 's/^file \(.*\) is not owned by any package$/\1/p' \
  | grep -v -E '^/etc/(ssh/ssh_host_|machine-id|adjtime|ld.so.cache|pki/|selinux/targeted/(active|policy)|udev/hwdb.bin|lvm/(archive|backup)/|cloud/|resolv.conf|hostname|aliases.db|(group|gshadow|passwd|shadow|subuid|subgid)-$)' \
  | sort -u > "$out/etc-unowned"
rm -f "$out/.etc-all"
awk -F: '$3>=1000 && $3<60000{print $1":"$3":"$4":"$6":"$7}' /etc/passwd | sort > "$out/users"
awk -F: '$3>=1000 && $3<60000{print $1":"$3":"}' /etc/group | sort > "$out/groups"
awk -F: '$3<1000{print $1}' /etc/passwd | sort > "$out/system-users"
for f in /var/spool/cron/*; do [ -f "$f" ] && { echo "## $f"; cat "$f"; }; done > "$out/cron"
systemctl list-unit-files --type=service,timer,socket,mount --state=enabled --no-legend 2>/dev/null | awk '{print $1}' | sort > "$out/units-enabled"
# owning package of each enabled unit ("-" = no package: written by hand or by a tool)
while read -r u; do f=$(systemctl show -P FragmentPath "$u" 2>/dev/null)
  o=$([ -n "$f" ] && rpm -qf --qf '%{NAME}' "$f" 2>/dev/null | grep -v 'not owned') ; echo "$u ${o:--}"
done < "$out/units-enabled" > "$out/units-owner"
find /etc/systemd/system -maxdepth 2 -type f 2>/dev/null | sort > "$out/units-custom"
ss -H -lntup 2>/dev/null | awk '{print $1, $5, $7}' | sort -u > "$out/listening"
grep -v -E '^\s*(#|$)' /etc/fstab > "$out/fstab"
lsblk -o NAME,SIZE,FSTYPE,UUID,MOUNTPOINT -n > "$out/lsblk"
cat /etc/sysctl.conf /etc/sysctl.d/*.conf 2>/dev/null | grep -v -E '^\s*(#|$)' > "$out/sysctl"
{ getenforce; semanage boolean -l -C; semanage fcontext -l -C; semanage port -l -C; } > "$out/selinux" 2>/dev/null
for z in $(firewall-cmd --get-active-zones 2>/dev/null | grep -v '^ '); do
  for x in $(firewall-cmd --zone="$z" --list-services) $(firewall-cmd --zone="$z" --list-ports); do echo "$z $x"; done
done 2>/dev/null | sort -u > "$out/firewall-open"
# app-dirs begin: application directories on the OS disk only (a data disk mounted at
# /var/lib/mysql or /opt moves with the cutover and is no blocker)
disk_of() { s=$(findmnt -no SOURCE -T "$1" 2>/dev/null); s=${s%%\[*}  # btrfs: /dev/sda2[/subvol]
  case "$s" in /dev/*) ;; *) return 0 ;; esac  # tmpfs, NFS...: not the OS disk
  lsblk -nrspo NAME,TYPE "$s" 2>/dev/null | awk '$2=="disk"{print $1}' | sort -u | tr '\n' ' '; }
osdisk=$(disk_of /)
for d in /opt/* /srv/* /home/* /var/lib/*; do
  [ -d "$d" ] || continue
  [ -z "$osdisk" ] || [ "$(disk_of "$d")" = "$osdisk" ] || continue
  du -sb --one-file-system "$d"
done 2>/dev/null | sort -rn | head -50 > "$out/app-dirs"
# app-dirs end
# os-analysis begin: what a package list does not show
rpm -qa --qf '%{NAME}\t%{VENDOR}\n' | grep -v -E '^gpg-pubkey' | grep -v -P '\t(Red Hat, Inc\.|\(none\))$' | sort -u > "$out/packages-vendor"
rpm -qa --qf '[%{FILENAMES}\n]' 2>/dev/null | sort -u > "$out/.owned"
# per directory of /opt, /srv, /usr/local on the OS disk: "<dir> <files no package owns> <bytes>"
for d in /opt/* /srv/* /usr/local/*; do
  [ -d "$d" ] && [ ! -L "$d" ] || continue
  [ -z "$osdisk" ] || [ "$(disk_of "$d")" = "$osdisk" ] || continue
  find "$d" -xdev -type f 2>/dev/null | sort | comm -23 - "$out/.owned" > "$out/.local"
  n=$(wc -l < "$out/.local"); [ "$n" -gt 0 ] || continue
  b=$(tr '\n' '\0' < "$out/.local" | du -cb --files0-from=- 2>/dev/null | tail -1 | cut -f1)
  echo "$d $n ${b:-0}"
done > "$out/local-files"
# Python modules installed by pip (metadata directory owned by no package)
for m in /usr/lib*/python3*/site-packages/*.*-info /usr/local/lib*/python3*/site-packages/*.*-info; do
  [ -e "$m" ] || continue
  grep -qxF "$m" "$out/.owned" && continue
  b=${m##*/}; b=${b%.dist-info}; echo "${b%.egg-info}"
done | sort -u > "$out/pip"
rm -f "$out/.owned" "$out/.local"
for e in podman docker; do command -v $e >/dev/null 2>&1 || continue
  $e ps -a --format '{{.Names}} {{.Image}} {{.Status}}' 2>/dev/null | sed "s/^/$e /"
done > "$out/containers"
ls -1 /etc/pki/ca-trust/source/anchors/ 2>/dev/null > "$out/ca-anchors"
# iface-bindings: configuration tied to an interface name or a MAC (the target has new MACs).
# Profiles written by cloud-init describe the VM's own NICs and are rebuilt on the target: skipped.
{
  firewall-cmd --get-active-zones 2>/dev/null | awk '/^[^ ]/{z=$1} /^ *interfaces:/{for(i=2;i<=NF;i++) print "firewalld zone=" z, $i}'
  for f in /etc/NetworkManager/system-connections/* /etc/sysconfig/network-scripts/ifcfg-*; do
    [ -f "$f" ] || continue; grep -q -i 'cloud-init' "$f" && continue
    grep -o -i -E '^(interface-name|mac-address|hwaddr|device|cloned-mac-address)=.*' "$f" 2>/dev/null | grep -v -i '=lo$' | sed "s#^#nm $f #"
  done
  grep -l -E 'ATTR\{address\}|NAME=' /etc/udev/rules.d/*.rules 2>/dev/null | sed 's/^/udev /'
  grep -r -l -E '\b(eth|ens|enP)[0-9]+' /etc/systemd/system /etc/keepalived /etc/sysconfig/iptables /etc/sysconfig/nftables.conf /etc/nftables 2>/dev/null \
    | while read -r f; do echo "ref $f $(grep -o -E '\b(eth|ens|enP)[0-9]+' "$f" | sort -u | tr '\n' ' ')"; done
} | sed 's/ *$//' | sort -u > "$out/iface-bindings"
# os-analysis end
if rpm -q pacemaker corosync >/dev/null 2>&1 || systemctl is-active -q pacemaker 2>/dev/null; then echo yes; else echo no; fi > "$out/pacemaker"
exit 0
