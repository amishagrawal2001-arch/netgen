# DPDK Scripts Migration Guide

`dpdk_start.sh` is gone. It bound a card without a look at what was on it, also
the management card, and its actions `test` and `all` ended in an error. Use
these instead:

| Old | New |
|-----|-----|
| `dpdk_start.sh --action deps` and `--action build` | `sudo ./install_dpdk.sh` |
| `dpdk_start.sh --action bind --bdf <PCI>` | `sudo ./dpdk_bind.sh bind <PCI>` |
| `dpdk_start.sh --action revert --bdf <PCI>` | `sudo ./dpdk_bind.sh unbind <PCI>` |
| `dpdk_start.sh --show` | `sudo ./dpdk_bind.sh status` or `sudo bash verify_dpdk.sh` |
| `dpdk_start.sh --action huge --hugepages-2mb <N>` | Client: Tools > DPDK > Configure Hugepages, or the admin page |
| `dpdk_start.sh --action test --bdf <PCI>` | `sudo dpdk-testpmd -l 0-1 -n 4 -a <PCI> -- --forward-mode=txonly --txpkts=64` |

The client does all of it with Tools > DPDK > Make DPDK Ready.
