#!/bin/bash
# This machine becomes the "server", as new as it can be. $1: docker | nodocker
set -euo pipefail
python -m pip -q install -r requirements.txt
sudo apt-get -qq update; sudo apt-get -qq install -y libegl1 libgl1 libxkbcommon0 libdbus-1-3 libfontconfig1 openssh-server >/dev/null
ssh-keygen -q -t ed25519 -N "" -f "$HOME/key"; ssh-keygen -q -t ed25519 -N "" -f "$HOME/wrong_key"
sudo mkdir -p /root/.ssh; sudo tee -a /root/.ssh/authorized_keys <"$HOME/key.pub" >/dev/null; sudo chmod 700 /root/.ssh; sudo chmod 600 /root/.ssh/authorized_keys
sudo systemctl restart ssh
if [ "$1" = nodocker ]; then
  sudo apt-get -qq purge -y 'docker*' 'containerd*' 'moby*' >/dev/null || true
  sudo rm -rf /var/lib/docker /var/lib/containerd; hash -r; ! command -v docker
fi
sudo apt-get -qq purge -y lldpd iputils-arping >/dev/null || true
sudo rm -rf /var/lib/apt/lists/*
. /etc/os-release; echo "server: $PRETTY_NAME, kernel $(uname -r), docker: $(command -v docker || echo none)"
df -h / /tmp | cat; free -m | head -2; lspci | grep -iE "ethernet|mellanox|network" || echo "no PCI network card"
ls /sys/module/vrf >/dev/null 2>&1 && echo "vrf: loaded" || { modprobe -n vrf && echo "vrf: there" || echo "vrf: MISSING"; }
