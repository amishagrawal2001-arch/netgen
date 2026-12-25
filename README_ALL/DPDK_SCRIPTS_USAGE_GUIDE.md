# DPDK Scripts Usage Guide

This guide explains when and how to use the DPDK scripts located in `/opt/OSTG/resources/dpdk/`.

## Available Scripts

1. **`verify_dpdk.sh`** - Check DPDK installation and PCI bindings
2. **`install_dpdk.sh`** - Install DPDK, the workers and hugepages
3. **`dpdk_bind.sh`** - Bind NICs to DPDK and give them back to Linux
4. **`dpdk_tx_worker.sh`** - Build the DPDK tx_worker application

---

## 1. `verify_dpdk.sh` - Verification Script

### **When to Use:**
- ✅ **First time setup** - Verify DPDK is installed correctly
- ✅ **Before using DPDK** - Check if devices are bound and hugepages configured
- ✅ **Troubleshooting** - Diagnose DPDK-related issues
- ✅ **Regular checks** - Monitor DPDK status

### **Usage:**
```bash
cd /opt/OSTG/resources/dpdk
sudo bash verify_dpdk.sh
```

### **What it checks:**
- DPDK library installation and version
- DPDK tools availability (`dpdk-devbind.py`, `dpdk-hugepages.py`)
- `tx_worker` binary existence and linking
- PCI device bindings (which devices are bound to DPDK)
- Kernel modules (vfio-pci, uio_pci_generic, etc.)
- Hugepages configuration
- Available PMD libraries

### **Example Output:**
```
✅ DPDK is installed and ready
⚠️  No devices bound to DPDK (using kernel drivers)
⚠️  Hugepages not configured
```

---

## 2. `install_dpdk.sh` - Install DPDK

```bash
cd /opt/OSTG/resources/dpdk
sudo ./install_dpdk.sh            # asks at each step
sudo ./install_dpdk.sh --auto     # asks nothing, binds no card
```

---

## 3. `dpdk_bind.sh` - Bind and Unbind NICs

#### **Show Current Status:**
```bash
sudo ./dpdk_bind.sh status
```

#### **Bind NIC to DPDK (Broadcom/BNXT, Intel):**
```bash
sudo ./dpdk_bind.sh bind 0000:8a:00.0

# A card with an address, a VLAN, a bond or a route is refused and nothing
# changes. Remove them first, or go on without them:
sudo ./dpdk_bind.sh bind 0000:8a:00.0 --force
```

#### **Return NIC to Linux:**
```bash
sudo ./dpdk_bind.sh unbind 0000:8a:00.0

# Specify kernel driver explicitly
sudo ./dpdk_bind.sh unbind 0000:8a:00.0 --kernel-driver bnxt_en
```

#### **Configure Hugepages:**
```bash
echo 1024 > /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages
```

The client (Tools > DPDK > Configure Hugepages) also saves the number for the
next start of the server.

#### **Test DPDK (smoke test):**
```bash
sudo dpdk-testpmd -l 0-1 -n 4 -a 0000:8a:00.0 -- --forward-mode=txonly --txpkts=64
```

### **Important Notes:**

**Mellanox/NVIDIA NICs (vendor 15b3):**
- ⚠️ **DO NOT bind to vfio-pci** - The `mlx5` PMD works with kernel driver `mlx5_core`
- ✅ Keep `mlx5_core` loaded
- ✅ Script automatically skips vfio-pci binding for Mellanox devices

**Broadcom/BNXT NICs:**
- ✅ Bind to `vfio-pci` for DPDK
- ✅ Use `bnxt_en` as kernel driver when reverting

---

## 4. `dpdk_tx_worker.sh` - Build DPDK Application

### **When to Use:**
- ✅ **First time build** - Build the `tx_worker` binary
- ✅ **After DPDK updates** - Rebuild after DPDK library changes
- ✅ **Code changes** - Rebuild after modifying `tx_worker.c`
- ✅ **Missing binary** - If `tx_worker` binary is missing

### **Usage:**

#### **Build with Dependencies Installation:**
```bash
cd /opt/OSTG/resources/dpdk
sudo ./dpdk_tx_worker.sh --install-deps
```

#### **Build Using Existing DPDK:**
```bash
# Using DPDK build tree
sudo ./dpdk_tx_worker.sh --dpdk-tree ~/SURAJ/dpdk

# Using pkg-config directory
sudo ./dpdk_tx_worker.sh --dpdk-pc-dir /usr/local/lib/x86_64-linux-gnu/pkgconfig
```

#### **Build and Install:**
```bash
sudo ./dpdk_tx_worker.sh --dpdk-tree ~/SURAJ/dpdk --install
```

### **Output:**
The binary will be built at:
```
/opt/OSTG/resources/dpdk/tx_worker/build/tx_worker
```

---

## Typical Workflow

### **Scenario 1: First Time DPDK Setup**

```bash
# 1. Verify current status
cd /opt/OSTG/resources/dpdk
sudo bash verify_dpdk.sh

# 2. Install DPDK, the workers and hugepages
sudo ./install_dpdk.sh

# 3. Bind NIC to DPDK (if Broadcom/BNXT)
sudo ./dpdk_bind.sh bind 0000:8a:00.0

# 4. Verify everything is ready
sudo bash verify_dpdk.sh
```

### **Scenario 2: Using DPDK for High-Speed Traffic**

```bash
# 1. Check status
cd /opt/OSTG/resources/dpdk
sudo bash verify_dpdk.sh

# 2. If hugepages not configured, set them up
echo 2048 > /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages

# 3. If NIC not bound (for Broadcom/BNXT), bind it
sudo ./dpdk_bind.sh bind 0000:8a:00.0

# 4. Verify
sudo bash verify_dpdk.sh

# 5. Now DPDK is ready - traffic generation will use DPDK automatically
#    when stream has DPDK enabled in the UI
```

### **Scenario 3: Revert NIC Back to Kernel**

```bash
# Unbind from DPDK and return to kernel driver
cd /opt/OSTG/resources/dpdk
sudo ./dpdk_bind.sh unbind 0000:8a:00.0

# Verify
sudo bash verify_dpdk.sh
```

### **Scenario 4: Troubleshooting**

```bash
# 1. Check overall status
cd /opt/OSTG/resources/dpdk
sudo bash verify_dpdk.sh

# 2. Check PCI bindings
dpdk-devbind.py --status

# 3. Check hugepages
cat /proc/meminfo | grep -i huge

# 4. Test DPDK
sudo dpdk-testpmd -l 0-1 -n 4 -a 0000:8a:00.0 -- --forward-mode=txonly --txpkts=64
```

---

## Quick Reference

| Script | Purpose | When to Use |
|--------|---------|-------------|
| `verify_dpdk.sh` | Check DPDK status | Before using DPDK, troubleshooting |
| `install_dpdk.sh` | Install DPDK | Initial setup |
| `dpdk_bind.sh` | Bind and unbind NICs | Before and after DPDK uses a card |
| `dpdk_tx_worker.sh` | Build DPDK app | Build/rebuild tx_worker binary |

---

## Common Commands Cheat Sheet

```bash
# Quick status check
sudo bash verify_dpdk.sh

# Show PCI bindings
dpdk-devbind.py --status

# Bind device to DPDK
sudo ./dpdk_bind.sh bind 0000:8a:00.0

# Unbind device (return to kernel)
sudo ./dpdk_bind.sh unbind 0000:8a:00.0

# Set hugepages
echo 1024 > /sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages

# Check hugepages
cat /proc/meminfo | grep HugePages
```

---

## Notes

- **All scripts require `sudo`** - DPDK operations need root privileges
- **Mellanox NICs** - Don't bind to vfio-pci, keep `mlx5_core` driver
- **Broadcom/BNXT NICs** - Bind to `vfio-pci` for DPDK
- **Hugepages are required** - DPDK needs hugepages to function
- **Verify before use** - Always run `verify_dpdk.sh` before using DPDK




