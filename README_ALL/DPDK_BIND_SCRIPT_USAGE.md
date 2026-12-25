# DPDK Bind Script Usage Guide

## Overview

`dpdk_bind.sh` is a standalone script for binding and unbinding NICs to/from DPDK drivers. The client and the admin page use it too.

## Features

- ✅ **Vendor-aware**: Automatically detects NIC vendor (NVIDIA, Broadcom, Intel, AMD)
- ✅ **Smart binding**: Handles vendor-specific requirements (e.g., Mellanox doesn't need binding)
- ✅ **Safety checks**: Refuses a card that is in use, and the card with the way to this server
- ✅ **Nothing half done**: When a bind fails, Linux gets the card back with its addresses and routes
- ✅ **Auto-detection**: Automatically detects kernel drivers for unbinding
- ✅ **User-friendly**: Clear status display with NIC-to-interface mapping

## Usage

### Show NIC Status

```bash
cd /opt/OSTG/resources/dpdk
sudo ./dpdk_bind.sh status
# or
sudo ./dpdk_bind.sh show
```

**Output:**
- Formatted table of all NICs
- PCI → Interface → Driver mapping
- Vendor information
- Binding recommendations

### Bind NIC to DPDK

```bash
# Basic binding
sudo ./dpdk_bind.sh bind 0000:8a:00.0

# Go on although the card has addresses, VLANs, a bond or routes. They are gone then
sudo ./dpdk_bind.sh bind 0000:8a:00.0 --force
```

**What it does:**
- Detects NIC vendor
- Warns if Mellanox (no binding needed)
- Refuses the card with the way to this server (its default route or an SSH session), also with `--force`. The admin page can do that after a question
- Refuses a card that is in use, unless you give `--force`
- Checks the IOMMU group and loads vfio-pci before it touches the card
- Brings interface down, unbinds from kernel driver, binds to vfio-pci
- Gives the card back to Linux when that fails, with its addresses, routes and MTU. It names what is lost, such as a VLAN

### Unbind NIC from DPDK

```bash
# Auto-detect kernel driver
sudo ./dpdk_bind.sh unbind 0000:8a:00.0

# Specify kernel driver explicitly
sudo ./dpdk_bind.sh unbind 0000:8a:00.0 --kernel-driver bnxt_en
```

**What it does:**
- Detects current driver
- Unbinds from vfio-pci
- Loads kernel driver
- Binds to kernel driver, and ends with an error when Linux did not take the card back
- Brings interface up

## Examples

### Example 1: Check Status

```bash
sudo ./dpdk_bind.sh status
```

Output:
```
Available Network Interfaces:

PCI Address     Interface            Driver          NUMA        Type       Status
────────────────────────────────────────────────────────────────────────────────────────────
0000:8a:00.0    ens5np0              bnxt_en         Node 1      Broadcom   
0000:9f:00.0    ens6np0              mlx5_core       Node 1      Mellanox   

NIC to Interface Mapping Summary:

  • 0000:8a:00.0 → ens5np0 (bnxt_en) - Device 1760
    Vendor: Broadcom (ID: 14e4)
    ✅ Bind to vfio-pci for DPDK

  • 0000:9f:00.0 → ens6np0 (mlx5_core) - MT2910 Family [ConnectX-7]
    Vendor: NVIDIA/Mellanox (ID: 15b3)
    ⚠️  KEEP kernel driver (mlx5_core) - DPDK mlx5 PMD works with kernel driver
```

### Example 2: Bind Broadcom NIC

```bash
sudo ./dpdk_bind.sh bind 0000:8a:00.0
```

Output:
```
[INFO] Binding 0000:8a:00.0 (Broadcom) to DPDK...
[INFO] Bringing interface ens5np0 down...
[INFO] Unbinding from bnxt_en...
[INFO] Loading vfio-pci driver...
[INFO] Binding to vfio-pci...
[✓] NIC bound to vfio-pci successfully
```

### Example 3: Bind a Card That Is in Use

```bash
sudo ./dpdk_bind.sh bind 0000:8a:00.0
```

Output:
```
[INFO] Binding 0000:8a:00.0 (Broadcom) to DPDK...
[✗] ens5np0 is in use: address 192.0.2.10/24. All of it is gone when DPDK takes the card. Nothing was changed.
[INFO] Remove it first, or use --force to go on
```

### Example 4: Unbind NIC

```bash
sudo ./dpdk_bind.sh unbind 0000:8a:00.0
```

Output:
```
[INFO] Unbinding 0000:8a:00.0 (Broadcom) from DPDK...
[INFO] Unbinding from vfio-pci...
[INFO] Loading kernel driver: bnxt_en
[INFO] Binding to kernel driver: bnxt_en
[INFO] Bringing interface ens5np0 up...
[✓] NIC bound to kernel driver successfully
```

### Example 5: Mellanox NIC (No Binding Needed)

```bash
sudo ./dpdk_bind.sh bind 0000:9f:00.0
```

Output:
```
[INFO] Binding 0000:9f:00.0 (NVIDIA/Mellanox) to DPDK...
[!] NVIDIA/Mellanox NIC detected - DO NOT bind to vfio-pci
[INFO] Mellanox mlx5 PMD works with kernel driver (mlx5_core)
[INFO] No binding needed for Mellanox/NVIDIA NICs
[✓] NIC is ready for DPDK (using kernel driver)
```

## Command Reference

| Command | Description |
|---------|-------------|
| `status` or `show` | Show NIC status and bindings |
| `bind <PCI>` | Bind NIC to DPDK (vfio-pci) |
| `bind <PCI> --force` | Bind although the card is in use |
| `unbind <PCI>` | Unbind NIC (return to kernel driver) |
| `unbind <PCI> --kernel-driver <drv>` | Unbind with specific kernel driver |

## Integration with install_dpdk.sh

Run by hand, `install_dpdk.sh` offers to bind a card and uses `dpdk_bind.sh` for it. With `--auto` it binds none.

## Troubleshooting

### Issue: Binding fails with "is in use"

**Solution:**
```bash
# Remove what the message names first, or go on without it
sudo ./dpdk_bind.sh bind 0000:8a:00.0 --force
```

### Issue: Cannot determine kernel driver

**Solution:**
```bash
# Specify kernel driver explicitly
sudo ./dpdk_bind.sh unbind 0000:8a:00.0 --kernel-driver bnxt_en
```

### Issue: vfio-pci not loaded

**Solution:**
The script automatically loads vfio-pci. If it fails:
```bash
sudo modprobe vfio-pci
```

## Notes

- **All operations require root/sudo**
- **Mellanox NICs**: No binding needed - script will detect and skip
- **A card in use**: refused - use `--force` to override
- **Kernel driver**: Auto-detected, but can be specified explicitly




