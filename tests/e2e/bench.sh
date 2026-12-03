#!/usr/bin/env bash
# End-to-end scenarios on an Azure resource group. Costs money while it runs.
#
#   RG=<rg> tests/e2e/bench.sh setup        fresh source (RHEL PAYG + data disk + httpd) and client VMs
#   RG=<rg> tests/e2e/bench.sh direct-ip    clients use the source private IP
#   RG=<rg> tests/e2e/bench.sh lb           clients use an internal Standard Load Balancer (created, then removed)
#   RG=<rg> tests/e2e/bench.sh appgw        clients use an Application Gateway (created, then removed)
#   RG=<rg> tests/e2e/bench.sh cleanup      delete what setup and the scenarios created
#
# Each scenario runs assess, create-target, compare, prepare, cutover then rollback, and prints the
# downtime seen by a client VM polling the service once per second.
# Environment (defaults match the maintainer's bench):
#   SRC     source VM (RHEL PAYG, httpd serving /data from a data disk)   default e2e-src
#   CLIENT  VM in the same subnet used as HTTP probe                     default e2e-client
#   ADOPT   existing MLS VM to use as target (create-target --adopt); empty = create from the catalogue
#   PARK    parking IP of a created target; SRC_PARK parking IP of the source (direct-IP path)
#   SVC_IP  service IP of the source (direct-IP path)
#   VNET, SNET, LOC, KEY, RHEL_URN
set -euo pipefail
export PYTHONWARNINGS=ignore
RG=${RG:?resource group}; LOC=${LOC:-francecentral}
SRC=${SRC:-e2e-src}; CLIENT=${CLIENT:-e2e-client}; ADOPT=${ADOPT:-}
VNET=${VNET:-e2e-vnet}; SNET=${SNET:-e2e-snet}
SVC_IP=${SVC_IP:-10.0.0.50}; SRC_PARK=${SRC_PARK:-10.0.0.40}; PARK=${PARK:-10.0.0.41}
LB_IP=${LB_IP:-10.0.0.60}; AGW_PREFIX=${AGW_PREFIX:-10.0.1.0/24}; AGW_IP=${AGW_IP:-10.0.1.10}
KEY=${KEY:-$HOME/.ssh/id_ed25519.pub}; URN=${RHEL_URN:-RedHat:RHEL:9-lvm-gen2:latest}
TAG="purpose=payg2mls-e2e"; RUN=${RUN:-runs-e2e}
HERE=$(cd "$(dirname "$0")/../.." && pwd); P="python3 -m payg2mls"
export PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}"

say() { echo "[$(date -u +%T)] $*"; }
guest() { # vm, script: run as root in the VM, print stdout
  az vm run-command invoke -g "$RG" -n "$1" --command-id RunShellScript --scripts "$2" \
    --query "value[0].message" -o tsv | sed -n '/\[stdout\]/,/\[stderr\]/p' | sed '1d;$d'
}

app() { # vm: data disk on LUN 0 mounted on /data by UUID, httpd serving /data/www
  az disk create -g "$RG" -l "$LOC" -n "$1-data" --size-gb 8 --sku StandardSSD_LRS --tags $TAG -o none
  az vm disk attach -g "$RG" --vm-name "$1" --name "$1-data" --lun 0 -o none
  guest "$1" 'set -e; d=/dev/disk/azure/scsi1/lun0; for i in $(seq 30); do [ -e $d ] && break; sleep 2; done
parted -s $d mklabel gpt mkpart data xfs 1MiB 100%; sleep 2; mkfs.xfs -q -f ${d}-part1
mkdir -p /data; echo "UUID=$(blkid -s UUID -o value ${d}-part1) /data xfs defaults,nofail 0 2" >> /etc/fstab; mount /data
dnf -q -y install httpd >/dev/null; mkdir -p /data/www; echo "e2e-ok" > /data/www/index.html
semanage fcontext -a -t httpd_sys_content_t "/data/www(/.*)?"; restorecon -R /data/www
sed -i "s#^DocumentRoot .*#DocumentRoot \"/data/www\"#" /etc/httpd/conf/httpd.conf
printf "<Directory \"/data/www\">\n Require all granted\n</Directory>\n" > /etc/httpd/conf.d/data.conf
firewall-cmd -q --permanent --add-service=http; firewall-cmd -q --reload; systemctl enable --now httpd; curl -s localhost'
}

probe() { # start a 1 s HTTP probe on the client against $1: epoch seconds, then UP (HTTP 200) or DOWN
  # Status code, not body: an Application Gateway answers 502 pages while the backend is down
  guest "$CLIENT" "pkill -x probe-loop; rm -f /root/probe.log
printf '#!/bin/bash\nwhile true; do c=\$(curl -s -o /dev/null -m 1 -w %%{http_code} http://$1/); [ \"\$c\" = 200 ] && r=UP || r=DOWN; echo \"\$(date -u +%%s) \$r \$c\"; sleep 1; done\n' > /root/probe-loop
chmod +x /root/probe-loop; nohup /root/probe-loop > /root/probe.log 2>&1 & sleep 3; tail -1 /root/probe.log"
}

downtime() { # longest DOWN streak in the probe log, in seconds
  guest "$CLIENT" "pkill -x probe-loop; awk '\$2==\"DOWN\"{if(!s)s=\$1; e=\$1} \$2!=\"DOWN\"&&s{d=e-s+1; if(d>m)m=d; s=0} END{if(s)print \"never-back\"; else print m+0}' /root/probe.log"
}

target_args() {
  if [[ -n $ADOPT ]]; then echo "--adopt $ADOPT"; else echo "--park-ip $PARK --ssh-key $KEY"; fi
}

scenario() { # label, service address, extra cutover arguments...
  # Every step checks its own status: set -e does not apply inside a function called with ||
  local label=$1 addr=$2; shift 2
  local run="$RUN/$label" t0 d
  rm -rf "$run"
  say "== $label: assess"
  $P assess --vm "$RG/$SRC" --run-dir "$run" --yes || { echo "FAIL $label: assess (blockers or error)"; return 1; }
  say "== $label: create-target"
  $P create-target --vm "$RG/$SRC" --run-dir "$run" --yes $(target_args) || { echo "FAIL $label: create-target"; return 1; }
  say "== $label: compare / prepare"
  $P compare --vm "$RG/$SRC" --run-dir "$run" --yes || { echo "FAIL $label: compare"; return 1; }
  $P prepare --vm "$RG/$SRC" --run-dir "$run" --yes || { echo "FAIL $label: prepare"; return 1; }
  probe "$addr"; sleep 5
  say "== $label: cutover"; t0=$(date +%s)
  $P cutover --vm "$RG/$SRC" --run-dir "$run" --yes --services httpd --probe-vm "$CLIENT" "$@" \
    || { echo "FAIL $label: cutover"; $P rollback --vm "$RG/$SRC" --run-dir "$run" --yes --probe-vm "$CLIENT" "$@"; return 1; }
  say "$label cutover: tool run $(( $(date +%s) - t0 )) s"; sleep 20
  d=$(downtime); echo "RESULT $label cutover downtime: $d s"
  [[ $d =~ ^[0-9]+$ ]] || { echo "FAIL $label: service not back after cutover"; return 1; }
  probe "$addr"; sleep 5
  say "== $label: rollback"; t0=$(date +%s)
  $P rollback --vm "$RG/$SRC" --run-dir "$run" --yes --probe-vm "$CLIENT" "$@" || { echo "FAIL $label: rollback"; return 1; }
  say "$label rollback: tool run $(( $(date +%s) - t0 )) s"; sleep 20
  d=$(downtime); echo "RESULT $label rollback downtime: $d s"
  [[ $d =~ ^[0-9]+$ ]] || { echo "FAIL $label: service not back after rollback"; return 1; }
}

src_nic() { az vm show -g "$RG" -n "$SRC" --query "networkProfile.networkInterfaces[0].id" -o tsv; }
src_ipc() { az network nic show --ids "$(src_nic)" --query "ipConfigurations[0].name" -o tsv; }

case "${1:?setup|direct-ip|lb|appgw|cleanup}" in
  setup)
    az group show -n "$RG" -o none
    az network vnet show -g "$RG" -n "$VNET" -o none 2>/dev/null || az network vnet create -g "$RG" -l "$LOC" -n "$VNET" \
      --address-prefixes 10.0.0.0/16 --subnet-name "$SNET" --subnet-prefixes 10.0.0.0/24 --tags $TAG -o none
    for vm in "$CLIENT" "$SRC"; do
      az vm create -g "$RG" -l "$LOC" -n "$vm" --image "$URN" --admin-username azureuser --ssh-key-values "$KEY" \
        --vnet-name "$VNET" --subnet "$SNET" --public-ip-address "" --nsg "" --size Standard_D2s_v5 \
        --security-type Standard --tags $TAG -o none
    done
    app "$SRC"
    az network nic ip-config update --ids "$(src_nic)/ipConfigurations/$(src_ipc)" --private-ip-address "$SVC_IP" -o none
    ;;
  direct-ip)
    scenario direct-ip "$SVC_IP" --park-ip "$SRC_PARK" --check "http://$SVC_IP/"
    ;;
  lb)
    say "creating internal load balancer $LB_IP"
    az network lb create -g "$RG" -n e2e-lb --sku Standard --vnet-name "$VNET" --subnet "$SNET" --frontend-ip-name fe \
      --private-ip-address "$LB_IP" --backend-pool-name be --tags $TAG -o none
    az network lb probe create -g "$RG" --lb-name e2e-lb -n http --protocol tcp --port 80 -o none
    az network lb rule create -g "$RG" --lb-name e2e-lb -n http --protocol tcp --frontend-port 80 --backend-port 80 \
      --frontend-ip-name fe --backend-pool-name be --probe-name http -o none
    az network nic ip-config address-pool add -g "$RG" --nic-name "$(basename "$(src_nic)")" --ip-config-name "$(src_ipc)" \
      --lb-name e2e-lb --address-pool be -o none
    rc=0; scenario lb "$LB_IP" --check "http://$LB_IP/" || rc=$?
    az network nic ip-config address-pool remove -g "$RG" --nic-name "$(basename "$(src_nic)")" --ip-config-name "$(src_ipc)" \
      --lb-name e2e-lb --address-pool be -o none || true
    az network lb delete -g "$RG" -n e2e-lb -o none
    exit $rc
    ;;
  appgw)
    say "creating Application Gateway $AGW_IP (Standard_v2, billed per hour: removed at the end)"
    az network vnet subnet show -g "$RG" --vnet-name "$VNET" -n e2e-agw -o none 2>/dev/null || \
      az network vnet subnet create -g "$RG" --vnet-name "$VNET" -n e2e-agw --address-prefixes "$AGW_PREFIX" -o none
    az network public-ip create -g "$RG" -n e2e-agw-pip --sku Standard --tags $TAG -o none
    srcip=$(az network nic show --ids "$(src_nic)" --query "ipConfigurations[0].privateIPAddress" -o tsv)
    az network application-gateway create -g "$RG" -n e2e-agw --sku Standard_v2 --capacity 1 --vnet-name "$VNET" \
      --subnet e2e-agw --public-ip-address e2e-agw-pip --private-ip-address "$AGW_IP" --servers "$srcip" \
      --priority 100 --tags $TAG -o none
    # create puts the default listener on the public front end: clients of this bench use the private one
    az network application-gateway http-listener update -g "$RG" --gateway-name e2e-agw -n appGatewayHttpListener \
      --frontend-ip appGatewayPrivateFrontendIP -o none
    probe "$AGW_IP"; sleep 20
    guest "$CLIENT" "tail -3 /root/probe.log"
    rc=0; scenario appgw "$AGW_IP" --check "http://$AGW_IP/" || rc=$?
    az network application-gateway delete -g "$RG" -n e2e-agw -o none
    az network public-ip delete -g "$RG" -n e2e-agw-pip -o none
    exit $rc
    ;;
  cleanup)
    az resource list -g "$RG" --tag "$TAG" --query "[].id" -o tsv | xargs -r az resource delete --ids -o none || true
    az resource list -g "$RG" --query "[?tags.purpose=='payg2mls'].id" -o tsv | xargs -r az resource delete --ids -o none || true
    az resource list -g "$RG" -o table
    ;;
esac
