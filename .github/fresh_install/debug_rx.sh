#!/bin/bash
# debug_rx.sh: on the server. rx_worker that prints a packet it does not recognise, now and 2 ms later.
set -e; rm -rf /root/dbg; cp -r /opt/netgen/resources/dpdk/rx_worker /root/dbg; cd /root/dbg; rm -rf build
python3 - <<'P'
t = open("rx_worker.c").read()
a = """                c->matched_bytes += bufs[i]->pkt_len;
            }"""
assert t.count(a) == 1
t = t.replace(a, """                c->matched_bytes += bufs[i]->pkt_len;
            } else {
                struct rte_mbuf *m = bufs[i]; const uint8_t *p = rte_pktmbuf_mtod(m, const uint8_t *);
                fprintf(stderr, "ODD packet %" PRIu64 " place %u of %u len %u data_len %u flags %" PRIx64 " bytes", c->pkts, i, n, m->pkt_len, m->data_len, m->ol_flags);
                for (int k = 0; k < 46; k++) fprintf(stderr, " %02x", p[k]);
                usleep(2000);
                fprintf(stderr, " | later %s", packet_matches(m) ? "RECOGNISED" : "the same");
                for (int k = 0; k < 46; k++) fprintf(stderr, " %02x", p[k]);
                fprintf(stderr, "\\n");
            }""")
open("rx_worker.c", "w").write(t)
P
export PKG_CONFIG_PATH=$(dirname $(find /usr/local /opt/netgen* -name libdpdk.pc 2>/dev/null | head -1)); gcc -O3 -o /root/rx_debug rx_worker.c $(pkg-config --cflags libdpdk) $(pkg-config --libs libdpdk) -Wl,-rpath,$(pkg-config --variable=libdir libdpdk) 2>&1 | grep -E "error|warning: unused" | head; ls -l /root/rx_debug
