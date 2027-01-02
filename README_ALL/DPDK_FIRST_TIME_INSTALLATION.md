# DPDK First-Time Installation Guide

This guide walks you through installing DPDK on the server for the first time.

## Prerequisites

- Root/sudo access
- Network connectivity (for downloading dependencies)
- At least 2GB free disk space
- A network interface card (NIC) that supports DPDK

## Step-by-Step Installation

### Step 1: Navigate to DPDK Scripts Directory

```bash
cd /opt/OSTG/resources/dpdk
```

### Step 2: Verify Current Status

First, check what's already installed:

```bash
sudo bash verify_dpdk.sh
```

This will show you:
- If DPDK is already installed
- Current PCI device bindings
- Hugepages status
- Available tools

### Step 3: Install DPDK

```bash
sudo ./install_dpdk.sh
```

**What this does:**
- Installs the build tools and libraries (`meson`, `ninja-build`, `libnuma-dev`, `libelf-dev`, ...)
- Clones DPDK if there is no source, or uses the one you give with `--dpdk-dir DIR`
- Compiles DPDK and installs it to `/usr/local/` (10-30 minutes depending on CPU)
- Builds the `tx_worker` and `rx_worker` programs
- Sets hugepages aside and loads the `vfio-pci` driver

It asks before it changes the boot settings of the server.

### Step 4: Verify DPDK Installation

Check if DPDK was installed successfully:

```bash
# Check DPDK version
pkg-config --modversion libdpdk

# Check DPDK libraries
ls -la /usr/local/lib/x86_64-linux-gnu/librte_*.so* | head -10

# Check DPDK tools
which dpdk-devbind.py
which dpdk-hugepages.py
```

Expected output:
- DPDK version: `25.11.0` (or similar)
- Libraries present in `/usr/local/lib/x86_64-linux-gnu/`
- Tools available in `/usr/local/bin/`

### Step 5: (Optional) Build tx_worker Again

The install builds it. After a change in `tx_worker.c`, build it again:

```bash
sudo ./dpdk_tx_worker.sh
```

Output: `/opt/OSTG/resources/dpdk/tx_worker/build/tx_worker`

### Step 6: Configure Hugepages (Required)

DPDK requires hugepages to function. The install sets 1024 aside. For another number:

```bash
# Set 1024 hugepages (2GB total) - adjust based on your needs
echo 1024 > /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages

# Verify
cat /proc/meminfo | grep HugePages
```

**Or use the admin page of the server.** It also saves the number for the next
start of the server, and it asks before it takes pages that other programs use.
The client sets pages aside only when there are none (Tools > DPDK > Setup DPDK).

### Step 7: (Optional) Bind NIC to DPDK

**Important:** This step depends on your NIC type:

#### For Broadcom/BNXT NICs:

```bash
# Find your PCI address first
dpdk-devbind.py --status

# Bind to DPDK (replace with your PCI address)
sudo ./dpdk_bind.sh bind 0000:8a:00.0

# A card with an address, a VLAN, a bond or a route is refused and nothing
# changes. Remove them first, or go on without them:
sudo ./dpdk_bind.sh bind 0000:8a:00.0 --force
```

The card with the way to this server is always refused here. Only the admin
page can bind it, after a question.

#### For Mellanox/NVIDIA NICs:

**DO NOT bind to vfio-pci!** Mellanox NICs work with the kernel driver:

```bash
# Keep mlx5_core driver loaded (default)
# DPDK mlx5 PMD works with kernel driver
# No binding needed!
```

### Step 8: Final Verification

Run the verification script to confirm everything is ready:

```bash
sudo bash verify_dpdk.sh
```

**Expected output:**
```
✅ DPDK is installed and ready
✅ X device(s) bound to DPDK (or ⚠️ using kernel drivers for Mellanox)
✅ Hugepages configured
```

### Step 9: (Optional) Test DPDK

Run a smoke test to verify DPDK works:

```bash
# Sends on this card until you press Enter
sudo dpdk-testpmd -l 0-1 -n 4 -a 0000:8a:00.0 -- --forward-mode=txonly --txpkts=64
```

## Complete Installation Script

Here's a complete script you can run:

```bash
#!/bin/bash
set -e

cd /opt/OSTG/resources/dpdk

echo "=== Step 1: Check Status ==="
sudo bash verify_dpdk.sh

echo ""
echo "=== Step 2: Install DPDK ==="
sudo ./install_dpdk.sh

echo ""
echo "=== Step 3: Final Verification ==="
sudo bash verify_dpdk.sh

echo ""
echo "=== Installation Complete! ==="
echo "Next steps:"
echo "  1. Bind NIC to DPDK (if Broadcom/BNXT):"
echo "     sudo ./dpdk_bind.sh bind <PCI_ADDRESS>"
echo "  2. Check a stream with DPDK in the client"
```

## Troubleshooting

### Issue: Network timeout during dependency installation

**Solution:** The script has retry logic. If it still fails:
```bash
# Try a different mirror or wait and retry
sudo apt-get update --option Acquire::http::Timeout=60
sudo ./install_dpdk.sh
```

### Issue: DPDK source not found

**Solution:** Clone DPDK first:
```bash
cd ~
git clone https://dpdk.org/git/dpdk
cd dpdk
git checkout v23.11
```

### Issue: Build fails with "rte_config.h not found"

**Solution:** Make sure DPDK is installed:
```bash
cd /opt/dpdk-build/build
sudo ninja install
```

### Issue: Permission denied

**Solution:** All DPDK operations require sudo:
```bash
sudo ./install_dpdk.sh
```

### Issue: Hugepages not persisting after reboot

**Solution:** Set them on the admin page of the server. It saves the number in
`/etc/sysctl.d/99-netgen-hugepages.conf`.

## Quick Reference

| Step | Command | Purpose |
|------|---------|---------|
| Check status | `sudo bash verify_dpdk.sh` | Verify installation |
| Install DPDK | `sudo ./install_dpdk.sh` | Build tools, DPDK, workers, hugepages |
| Build app | `sudo ./dpdk_tx_worker.sh` | Build tx_worker again |
| Set hugepages | `echo 1024 > /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages` | Configure hugepages |
| Bind NIC | `sudo ./dpdk_bind.sh bind <PCI>` | Bind to DPDK |
| Unbind NIC | `sudo ./dpdk_bind.sh unbind <PCI>` | Give back to Linux |

## Next Steps

After installation:

1. **Configure hugepages** (if not done)
2. **Bind NICs** (for Broadcom/BNXT only)
3. **Enable DPDK in UI** - When creating streams, check "Enable DPDK"
4. **Start traffic** - DPDK will be used automatically for high-speed generation

## Support

For issues, check:
- `README_ALL/DPDK_INSTALLATION_TROUBLESHOOTING.md` - Common issues
- `README_ALL/DPDK_SCRIPTS_USAGE_GUIDE.md` - Script usage
- Server logs: `/var/log/ostg-server.log`




