#!/bin/bash
# vm.sh RELEASE: a stock Ubuntu Server as a virtual machine, with 3 pairs of cards. SSH on 2222, netgen on 5050.
set -euo pipefail
sudo apt-get -qq update; sudo apt-get -qq install -y qemu-system-x86 qemu-utils cloud-image-utils libegl1 libgl1 libxkbcommon0 libdbus-1-3 libfontconfig1 >/dev/null
python -m pip -q install -r requirements.txt
mkdir -p "$HOME/vm" "$HOME/.ssh"; cd "$HOME/vm"; ssh-keygen -q -t ed25519 -N "" -f "$HOME/key"; ssh-keygen -q -t ed25519 -N "" -f host
curl -fsSL -o base.img "https://cloud-images.ubuntu.com/releases/$1/release/ubuntu-$1-server-cloudimg-amd64.img"; ls -lh base.img
qemu-img create -q -f qcow2 -b base.img -F qcow2 disk.qcow2 40G
{ echo "#cloud-config"; echo "hostname: server"; echo "disable_root: false"; echo "users: [{name: root, lock_passwd: true, ssh_authorized_keys: ['$(cat "$HOME/key.pub")']}]"
  echo "ssh_deletekeys: true"; echo "ssh_keys:"; echo "  ed25519_private: |"; sed 's/^/    /' host; echo "  ed25519_public: $(cat host.pub)"; } > user-data
cloud-localds seed.iso user-data; echo "[localhost]:2222 $(cut -d' ' -f1,2 host.pub)" >> "$HOME/.ssh/known_hosts"
cards=""; n=0; mac=10
for kind in e1000e igb virtio-net-pci; do
  n=$((n+1)); more=""; [ $kind = virtio-net-pci ] && more=",disable-legacy=on,iommu_platform=on,ats=on"
  for side in 0 1; do mac=$((mac+1)); id="c$n$side"
    cards="$cards -device pcie-root-port,id=rp$n$side,chassis=$((n*2+side)),slot=$((n*2+side)) -netdev hubport,id=$id,hubid=$n -device $kind,netdev=$id,bus=rp$n$side,mac=52:54:00:aa:00:$mac$more"; done
done
dump=""; for side in 0 1; do dump="$dump -object filter-dump,id=d$side,netdev=c2$side,file=$PWD/c2$side.pcap,maxlen=96"; done
sudo qemu-system-x86_64 -machine q35,accel=kvm,kernel-irqchip=split -cpu host -smp 4 -m 11G -device intel-iommu,intremap=on,caching-mode=on,device-iotlb=on -display none -daemonize -pidfile vm.pid -serial file:console.txt \
  -drive file=disk.qcow2,if=virtio,cache=unsafe -drive file=seed.iso,if=virtio,format=raw,readonly=on -netdev user,id=n0,hostfwd=tcp:127.0.0.1:2222-:22,hostfwd=tcp:127.0.0.1:5050-:5050 -device virtio-net-pci,netdev=n0,mac=52:54:00:aa:00:01 $cards $dump
for i in $(seq 90); do bash -c "$SSH true" 2>/dev/null && break; sleep 2; done
$SSH 'cloud-init status --wait >/dev/null; . /etc/os-release; echo "server: $PRETTY_NAME, kernel $(uname -r), python $(python3 --version)"; sudo --version | head -1; ls --version | head -1; systemctl --version | head -1; apt --version
for t in docker curl wget git gcc make ss modprobe nft iptables lspci ethtool ip; do printf "%s=%s " $t "$(command -v $t || echo NONE)"; done; echo; df -h / | cat; free -m | head -2; ip -br link; cat /proc/cmdline; ls /sys/kernel/iommu_groups | wc -l
modprobe -n vrf && echo "vrf: there" || { echo "vrf: MISSING"; apt-get -qq update; apt-cache policy linux-modules-extra-$(uname -r) | head -3; }'
