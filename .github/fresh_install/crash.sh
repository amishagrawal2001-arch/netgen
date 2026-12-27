#!/bin/bash
# crash.sh: on the server. One receiver alone, with its exit code and where it stopped.
cd /tmp; A=0000:03:00.0; B=0000:04:00.0; lspci -nn | grep -i ethernet; ldd /usr/local/bin/rx_worker | grep -E "ethdev|e1000|not found"
timeout 8 /usr/local/bin/rx_worker -l 0,1 -n 4 --file-prefix c1 --huge-unlink -a $B -- --stream-id s --rx-queues 1 --dst-port 50101 > c.txt 2> c.err; echo "exit code $?"; tail -3 c.err; dmesg | tail -6
DEBIAN_FRONTEND=noninteractive apt-get -qq install -y gdb >/dev/null 2>&1
timeout 60 gdb -q -batch -ex run -ex bt -ex "info registers rip" -ex "x/4i \$rip" -ex "info locals" --args /usr/local/bin/rx_worker -l 0,1 -n 4 --file-prefix c2 --huge-unlink -a $B -- --stream-id s --rx-queues 1 --dst-port 50101 --duration 5 2>&1 | tail -32
timeout 8 /usr/local/bin/rx_worker -l 0,1 -n 4 --file-prefix c3 --huge-unlink --log-level='pmd.*:8' -a $B -- --stream-id s --rx-queues 1 --dst-port 50101 --duration 3 2>&1 | tail -25
