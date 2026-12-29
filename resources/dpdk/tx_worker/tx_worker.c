// tx_worker.c — DPDK UDP TX worker (multi-queue, fast, bnxt/mlx5 safe)
#define _GNU_SOURCE
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <signal.h>
#include <unistd.h>
#include <inttypes.h>
#include <getopt.h>
#include <arpa/inet.h>
#include <endian.h>
#include <errno.h>
#include <fcntl.h>
#include <net/if.h>
#include <poll.h>
#include <stdarg.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <time.h>

#include <rte_eal.h>
#include <rte_ethdev.h>
#include <rte_flow.h>
#include <rte_mbuf.h>
#include <rte_cycles.h>
#include <rte_ether.h>
#include <rte_ip.h>
#include <rte_udp.h>
#include <rte_memcpy.h>
#include <rte_lcore.h>
#include <rte_launch.h>

#define MAX_TX_WORKERS 32
#define MIN_FRAME 60
#define MAX_FRAME 16000
#define LINK_WAIT_S 5
#define FRAME_EXTRA 26        /* Ethernet header, two VLAN tags and checksum */

/* One-way latency timestamp header.
 *
 * Embedded at the START of the UDP payload when --enable-timestamps is
 * passed and payload_len >= sizeof(struct nlat_hdr). A receiver-side
 * sniffer (utils/latency_sampler.py) decodes this and computes
 *   latency_ns = rx_clock_monotonic - tx_ns
 *
 * Both ends use CLOCK_MONOTONIC nanoseconds so they trivially agree
 * on a same-host loopback test. Cross-host requires the two boxes to
 * be PTP-synced — without that, only RTT (not one-way) is meaningful.
 *
 * Wire order: magic+reserved are big-endian; tx_ns is big-endian uint64.
 */
#define NLAT_MAGIC 0x4e4c4154u   /* "NLAT" */
#define NLAT_HDR_LEN 16

static inline uint64_t netgen_now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static volatile int keep_running = 1;
static void handle_sigint(int sig){ (void)sig; keep_running = 0; }

/* Per-worker context. One per TX queue. */
struct tx_worker_ctx {
    uint16_t port_id;
    uint16_t queue_id;
    uint64_t pps;             /* this worker's share (0 = flood) */
    uint64_t limit;           /* stop after so many packets */
    uint32_t workers;
    uint32_t burst;
    uint32_t hdr_len;
    uint32_t payload_len;
    uint32_t l2_len, l3_len, l4_len;
    uint64_t tx_off;
    int      no_udp_csum;
    char     stream_id[64];
    const uint8_t *hdr_template;
    struct rte_mempool *mp;
    /* Per-flow incrementing fields. count=0 means fixed (default).
     * Otherwise each TX packet bumps the field by 1, wrapping at
     * `count` distinct values. Useful for hashing tests where the
     * NIC / DUT distributes flows by 5-tuple.
     *
     *   src_ip_count / dst_ip_count   — wrap N IPv4 addresses
     *                                   starting at base_src_ip
     *                                   / base_dst_ip
     *   src_port_count / dst_port_count — wrap N UDP ports
     */
    uint32_t base_src_ip, base_dst_ip;       /* network-byte-order */
    uint16_t base_src_port, base_dst_port;   /* host order */
    uint32_t src_ip_count, dst_ip_count;
    uint32_t src_port_count, dst_port_count;
    /* One-way latency timestamping. When nonzero, each packet's UDP
     * payload starts with a 16-byte nlat_hdr (magic + tx_ns). */
    int enable_timestamps;
    /* outputs (read by main, written by worker) */
    volatile uint64_t sent;
    volatile uint64_t dropped;
    volatile int done;
} __rte_cache_aligned;

static int parse_mac(const char *s, struct rte_ether_addr *a){
    unsigned int b[6];
    if (sscanf(s, "%02x:%02x:%02x:%02x:%02x:%02x",
               &b[0],&b[1],&b[2],&b[3],&b[4],&b[5]) != 6) return -1;
    for (int i=0;i<6;i++) a->addr_bytes[i] = (uint8_t)b[i];
    return 0;
}

/* The value of an option. Ends the program when it is not a number from min to max. */
static uint64_t number(const char *option, const char *text, uint64_t min, uint64_t max){
    char *end = NULL;
    errno = 0;
    unsigned long long v = strtoull(text, &end, 10);
    if (text[0] < '0' || text[0] > '9' || *end || errno || v < min || v > max)
        rte_exit(EXIT_FAILURE, "invalid --%s: must be %" PRIu64 " to %" PRIu64 ", got %s\n",
                 option, min, max, text);
    return v;
}

static void usage(const char *p){
    fprintf(stderr,
      "Usage: %s EAL... -- --src-mac XX:.. --dst-mac YY:.. --src-ip A.B.C.D --dst-ip E.F.G.H \n"
      "                 [--src-port P] [--dst-port P] [--vlan VID] --size BYTES --pps N --duration SEC \n"
      "                 --stream-id STR [--burst N] [--no-udp-csum] [--tx-cores N] [--wait]\n", p);
}

static int invalid(const char *option, const char *value){
    fprintf(stderr, "invalid --%s: %s\n", option, value);
    return 1;
}

static uint16_t csum_ip4(void *iphdr){
    struct rte_ipv4_hdr *ip = (struct rte_ipv4_hdr*)iphdr;
    ip->hdr_checksum = 0;
    return rte_ipv4_cksum(ip);
}

/* With a checksum field of 0. Only the first `len` bytes: zeros change nothing. */
static inline uint16_t csum_udp4(const struct rte_ipv4_hdr *ip, const struct rte_udp_hdr *udp, uint32_t len){
    uint32_t sum = (uint32_t)rte_raw_cksum(udp, len) + rte_ipv4_phdr_cksum(ip, 0);
    sum = (sum & 0xffff) + (sum >> 16);
    return sum == 0xffff ? 0xffff : (uint16_t)~sum;
}

/* ---- The MTU of the port. The same text stands in tx_worker.c and rx_worker.c ----
 *
 * mlx5 shares its card with Linux and gives it the MTU that we configure. But the
 * other streams on the port need theirs: with a smaller one, even for the second
 * that a start takes, the card throws away their long frames. So the driver only
 * gets it raised, and the last program that needs it so puts the old one back. */
#ifndef LINUX_IOCTL         /* the tests have their own */
#define LINUX_IOCTL(fd, request, arg) ((int)syscall(SYS_ioctl, fd, request, arg))
#define DRIVER_IOCTL ioctl
#endif
#ifndef MTU_NOTE
#define MTU_NOTE "/run/netgen-mtu-"
#endif
static int g_mtu_may_fall;
static int g_told_mtu;      /* what the driver believes to have set, 0 = it has */
static int g_mtu_note = -1; /* the open file: the old MTU, then those that we set */

static int mtu_of(const char *name, int new_mtu)        /* 0: only tell it */
{
    struct ifreq req;
    memset(&req, 0, sizeof(req));
    snprintf(req.ifr_name, sizeof(req.ifr_name), "%s", name);
    int s = socket(AF_INET, SOCK_DGRAM, 0);
    if (s < 0) return 0;
    req.ifr_mtu = new_mtu;
    int mtu = LINUX_IOCTL(s, new_mtu ? SIOCSIFMTU : SIOCGIFMTU, &req) == 0 ? req.ifr_mtu : 0;
    close(s);
    return mtu;
}

/* The MTU that Linux has for a card which it shares with DPDK (mlx5), else 0. */
static int linux_mtu(unsigned int if_index)
{
    char name[IF_NAMESIZE];
    return if_index && if_indextoname(if_index, name) ? mtu_of(name, 0) : 0;
}

/* The driver calls this one and not that of the C library. */
int DRIVER_IOCTL(int fd, unsigned long request, ...)
{
    va_list rest;
    va_start(rest, request);
    void *arg = va_arg(rest, void *);
    va_end(rest);
    struct ifreq *req = arg;
    if (request == SIOCSIFMTU && req) {
        g_told_mtu = !g_mtu_may_fall && req->ifr_mtu < mtu_of(req->ifr_name, 0) ? req->ifr_mtu : 0;
        if (g_told_mtu) return 0;
    } else if (request == SIOCGIFMTU && req && g_told_mtu) {
        req->ifr_mtu = g_told_mtu;
        return 0;
    }
    return LINUX_IOCTL(fd, request, arg);
}

static int noted_mtu(int wanted)        /* is it there? 0: the old one */
{
    char text[4096];
    ssize_t n = pread(g_mtu_note, text, sizeof(text) - 1, 0);
    text[n > 0 ? n : 0] = 0;
    if (!wanted) return atoi(text);
    for (char *line = strchr(text, '\n'); line; line = strchr(line + 1, '\n'))
        if (atoi(line + 1) == wanted) return 1;
    return 0;
}

static void note_mtu(int mtu)
{
    if (g_mtu_note >= 0 && !(noted_mtu(0) && noted_mtu(mtu)) && dprintf(g_mtu_note, "%d\n", mtu) < 0)
        fprintf(stderr, "could not note MTU %d\n", mtu);
}

/* Before a start for long frames. Whoever needs them holds a lock on the file. */
static void share_mtu(unsigned int if_index)
{
    char name[IF_NAMESIZE], path[sizeof(MTU_NOTE) + IF_NAMESIZE];
    if (!if_index || !if_indextoname(if_index, name)) return;
    snprintf(path, sizeof(path), MTU_NOTE "%s", name);
    g_mtu_note = open(path, O_RDWR | O_CREAT | O_APPEND | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (g_mtu_note < 0) return;
    if (flock(g_mtu_note, LOCK_EX | LOCK_NB) == 0 && ftruncate(g_mtu_note, 0) == 0)
        note_mtu(linux_mtu(if_index));          /* nobody else is here */
    flock(g_mtu_note, LOCK_SH);
}

/* After a start with `port_mtu`, when Linux had `before`. Not when others still
 * need it, and not when somebody else has changed it since. */
static void put_mtu_back(uint16_t port_id, unsigned int if_index, int port_mtu, int before)
{
    int now = linux_mtu(if_index), ours = now == port_mtu;
    if (g_mtu_note >= 0) {
        ours = flock(g_mtu_note, LOCK_EX | LOCK_NB) == 0 && noted_mtu(now);
        before = noted_mtu(0);
    }
    if (ours && before > 0 && before < now) {
        g_mtu_may_fall = 1;
        if (rte_eth_dev_set_mtu(port_id, (uint16_t)before) != 0)
            fprintf(stderr, "could not put back MTU %d\n", before);
        g_mtu_may_fall = 0;
    }
    if (g_mtu_note >= 0) close(g_mtu_note);
    g_mtu_note = -1;
}
/* ---- until here ---- */

/* The card sends no frame that is longer than its MTU: with mlx5 that of Linux. */
static int mtu_too_small(unsigned int if_index, uint32_t mtu){
    int now = linux_mtu(if_index);
    return mtu > (uint32_t)(now > 0 ? now : RTE_ETHER_MTU);
}

/* 0 also when the driver can't tell. */
static int link_is_down(uint16_t port_id){
    struct rte_eth_link link;
    memset(&link, 0, sizeof(link));
    return rte_eth_link_get_nowait(port_id, &link) == 0 && link.link_status != RTE_ETH_LINK_UP;
}

/* Configures and starts the port for packets of `mtu` bytes. *step names what went wrong. */
static int start_port(uint16_t port_id, uint16_t nb_rxq, uint16_t nb_txq,
                      const struct rte_eth_conf *conf, const struct rte_eth_dev_info *info,
                      uint32_t mtu, struct rte_mempool *mp, const char **step){
    uint16_t nb_rxd = 1024, nb_txd = 1024;
    int rc;

    *step = "dev_configure";
    rc = rte_eth_dev_configure(port_id, nb_rxq, nb_txq, conf);
    if (rc < 0) return rc;

    *step = "adjust_desc";
    rc = rte_eth_dev_adjust_nb_rx_tx_desc(port_id, &nb_rxd, &nb_txd);
    if (rc < 0) return rc;

    if (mtu_too_small(info->if_index, mtu)){
        *step = "set_mtu";
        rc = rte_eth_dev_set_mtu(port_id, (uint16_t)conf->rxmode.mtu);
        if (rc < 0 && rc != -ENOTSUP) return rc;
    }

    if (nb_rxq){
        struct rte_eth_rxconf rxq_conf = info->default_rxconf;
        rxq_conf.offloads &= info->rx_offload_capa;
        *step = "rxq_setup";
        rc = rte_eth_rx_queue_setup(port_id, 0, nb_rxd, rte_eth_dev_socket_id(port_id), &rxq_conf, mp);
        if (rc < 0) return rc;
    }

    struct rte_eth_txconf txq_conf = info->default_txconf;
    txq_conf.offloads = (txq_conf.offloads | conf->txmode.offloads) & info->tx_offload_capa;
    *step = "txq_setup";
    for (uint16_t q=0; q<nb_txq; q++){
        rc = rte_eth_tx_queue_setup(port_id, q, nb_txd, rte_eth_dev_socket_id(port_id), &txq_conf);
        if (rc < 0) return rc;
    }

    *step = "dev_start";
    return rte_eth_dev_start(port_id);
}

/* The server reads these lines: add only at the end. `due`: so many should have
 * been sent by now, 0 = no rate was asked for. */
static void print_stat(const char *stream_id, uint64_t sent, uint64_t dropped, uint32_t frame_size,
                       uint64_t pps, uint32_t burst, uint32_t tx_cores, uint64_t tx_off, int link_down,
                       uint64_t due){
    printf("STAT stream=%s tx=%" PRIu64 " drop=%" PRIu64 " frame=%u pps_target=%" PRIu64
           " burst=%u tx_cores=%u offload=0x%llx due=%" PRIu64 "%s\n",
           stream_id, sent, dropped, frame_size, pps, burst, tx_cores,
           (unsigned long long)tx_off, due, link_down ? " link=down" : "");
    fflush(stdout);
}

/* Per-worker TX loop. Pinned to one lcore, drains one TX queue. */
static int tx_loop(void *arg){
    struct tx_worker_ctx *c = (struct tx_worker_ctx *)arg;

    const uint16_t port_id   = c->port_id;
    const uint16_t queue_id  = c->queue_id;
    const uint32_t burst     = c->burst;
    const uint32_t hdr_len   = c->hdr_len;
    const uint32_t payload_len = c->payload_len;
    const uint32_t l2_len    = c->l2_len;
    const uint32_t l3_len    = c->l3_len;
    const uint32_t l4_len    = c->l4_len;
    const uint64_t tx_off    = c->tx_off;
    /* Without help from the card the UDP checksum needs the finished packet. */
    const int sw_udp_csum    = !c->no_udp_csum && !(tx_off & RTE_ETH_TX_OFFLOAD_UDP_CKSUM);
    const int hw_udp_csum    = !c->no_udp_csum && (tx_off & RTE_ETH_TX_OFFLOAD_UDP_CKSUM);
    uint64_t tx_flags = 0;
    if (tx_off & RTE_ETH_TX_OFFLOAD_IPV4_CKSUM) tx_flags |= RTE_MBUF_F_TX_IPV4 | RTE_MBUF_F_TX_IP_CKSUM;
    if (hw_udp_csum)                            tx_flags |= RTE_MBUF_F_TX_IPV4 | RTE_MBUF_F_TX_UDP_CKSUM;

    uint64_t tsc_hz = rte_get_timer_hz();
    if (tsc_hz == 0) tsc_hz = 1000000ULL;
    uint64_t cycles_per_burst = 0;
    if (c->pps > 0){
        cycles_per_burst = (uint64_t)((double)tsc_hz * (double)burst / (double)c->pps);
        if (cycles_per_burst == 0) cycles_per_burst = 1;
    }
    /* A worker that is later than this (it had no CPU) leaves out the missed
     * packets. Made up for, they would be a burst at line rate. */
    const uint64_t max_late = RTE_MAX(tsc_hz / 200, cycles_per_burst);
    /* What it still makes up for goes out at 4/3 of the rate. When Linux held all
     * cores for half a millisecond, they sent it at once: faster than a card can
     * take small packets, and the loss looked like one of the receiver. */
    const uint64_t least_gap = cycles_per_burst - cycles_per_burst / 4;

    /* The workers take turns, else a slow stream comes in groups of tx_cores. */
    uint64_t next_tsc = rte_get_timer_cycles() + cycles_per_burst / c->workers * queue_id;
    uint64_t not_before = next_tsc;
    uint64_t seq = 0;
    uint64_t left = c->limit;
    uint64_t local_sent = 0, local_dropped = 0;

    while (keep_running && left > 0){
        /* Pacing — only if a target pps was set (pps=0 means line-rate flood) */
        if (cycles_per_burst > 0){
            uint64_t now = rte_get_timer_cycles();
            const uint64_t due = RTE_MAX(next_tsc, not_before);
            while (now < due && keep_running){
                uint64_t us = ((due - now) * 1000000ULL) / tsc_hz;
                if (us == 0) break;
                /* In steps: Stop must not wait for the next packet. A slow stream
                 * needs no whole core; the last millisecond is waited out exactly. */
                if (us > 2000) rte_delay_us_sleep(us > 11000 ? 10000 : (unsigned)us - 1000);
                else rte_delay_us_block((unsigned)us);
                now = rte_get_timer_cycles();
            }
            if (!keep_running) break;
            if (now > next_tsc + max_late) next_tsc = now;
            not_before = RTE_MAX(now, due) + least_gap;
        }

        struct rte_mbuf *pkts[1024];
        uint16_t need = left < burst ? (uint16_t)left : (uint16_t)burst;
        if (rte_pktmbuf_alloc_bulk(c->mp, pkts, need) < 0){
            rte_delay_us_block(50);
            continue;
        }
        next_tsc += cycles_per_burst;
        left -= need;

        /* v0.5.380 (audit stream-gen T1): jumbo-frame NULL-mbuf
         * crash + mempool leak. Pre-fix, when
         * `rte_pktmbuf_append(m, hdr_len + payload_len)` returned
         * NULL (requested len > mbuf tailroom — happens once the
         * combined frame exceeds the default mbuf's ~2 KiB data
         * room), we set `pkts[i] = NULL` but left the NULL in the
         * array AND never freed the original mbuf. The subsequent
         * `rte_eth_tx_burst(port, queue, pkts, need)` iterated
         * pkts[] and dereferenced a NULL → SIGSEGV in the PMD
         * (observed on jumbo streams > 2100 B on both ixgbe and
         * mlx5). The un-appended mbufs also leaked one per
         * failure — a jumbo stream at 500 kpps drains the
         * mempool in under 30 s and TX stalls silently.
         *
         * Fix: on NULL, free the mbuf immediately, count it as
         * dropped, and compact the array so the tx_burst call
         * only sees valid mbufs. `built` is the compacted count.
         */
        uint16_t built = 0;

        /* Build packets from template */
        for (uint16_t i=0; i<need; i++){
            struct rte_mbuf *m = pkts[i];
            uint8_t *p = (uint8_t*)rte_pktmbuf_append(m, hdr_len + payload_len);
            if (!p){
                /* Return the un-appendable mbuf to the mempool
                 * and count it as a drop. Do NOT leave a NULL
                 * slot in pkts[] — rte_eth_tx_burst would
                 * dereference it. */
                rte_pktmbuf_free(m);
                local_dropped++;
                continue;
            }
            pkts[built++] = m;

            rte_memcpy(p, c->hdr_template, hdr_len);

            /* Per-flow field incrementing. When src_ip_count/dst_ip_count/
             * src_port_count/dst_port_count are non-zero, the field wraps
             * over that many values, giving the DUT distinct 5-tuples to
             * hash on. Skipped entirely when all four counts are 0.
             *
             * Position of each field is relative to the rendered header
             * template — consts captured outside the per-burst loop. */
            if (c->src_ip_count > 1 || c->dst_ip_count > 1
                || c->src_port_count > 1 || c->dst_port_count > 1) {
                struct rte_ipv4_hdr *ip4 =
                    (struct rte_ipv4_hdr *)(p + l2_len);
                struct rte_udp_hdr *udp =
                    (struct rte_udp_hdr *)(p + l2_len + l3_len);

                if (c->src_ip_count > 1) {
                    uint32_t step = (uint32_t)(seq % c->src_ip_count);
                    /* base_src_ip is network-byte-order; bump host-order
                     * then convert back so wrap math is straight-forward. */
                    uint32_t base_h = rte_be_to_cpu_32(c->base_src_ip);
                    ip4->src_addr = rte_cpu_to_be_32(base_h + step);
                }
                if (c->dst_ip_count > 1) {
                    uint32_t step = (uint32_t)(seq % c->dst_ip_count);
                    uint32_t base_h = rte_be_to_cpu_32(c->base_dst_ip);
                    ip4->dst_addr = rte_cpu_to_be_32(base_h + step);
                }
                if (c->src_port_count > 1) {
                    uint16_t step = (uint16_t)(seq % c->src_port_count);
                    udp->src_port = rte_cpu_to_be_16(c->base_src_port + step);
                }
                if (c->dst_port_count > 1) {
                    uint16_t step = (uint16_t)(seq % c->dst_port_count);
                    udp->dst_port = rte_cpu_to_be_16(c->base_dst_port + step);
                }
                /* Recompute what the addresses change in the header: the IP
                 * checksum if the card doesn't do it, and the part of the UDP
                 * checksum that the card wants from us. */
                if (!(tx_off & RTE_ETH_TX_OFFLOAD_IPV4_CKSUM)) {
                    ip4->hdr_checksum = csum_ip4(ip4);
                }
                if (hw_udp_csum && (c->src_ip_count > 1 || c->dst_ip_count > 1)) {
                    udp->dgram_cksum = rte_ipv4_phdr_cksum(ip4, tx_flags);
                }
            }

            /* One-way latency timestamp. Written into the FIRST 16 bytes
             * of UDP payload when enabled. RX-side sniffer decodes via
             * magic, computes latency = clock_gettime(MONOTONIC) - tx_ns.
             * Skipped silently if payload doesn't fit (frame too small). */
            int ts_off = 0;
            if (c->enable_timestamps && payload_len >= NLAT_HDR_LEN) {
                uint8_t *pl = p + hdr_len;
                uint32_t magic = htobe32(NLAT_MAGIC);
                uint32_t reserved = 0;
                uint64_t tx_ns = htobe64(netgen_now_ns());
                memcpy(pl + 0, &magic, 4);
                memcpy(pl + 4, &reserved, 4);
                memcpy(pl + 8, &tx_ns, 8);
                ts_off = NLAT_HDR_LEN;
            }

            /* payload signature — include queue id so each worker's pkts are unique */
            uint32_t used = 0;      /* so many bytes of the payload are not zero */
            if (payload_len){
                uint8_t *pl = p + hdr_len + ts_off;
                uint32_t avail = payload_len - (uint32_t)ts_off;
                int n = (avail > 0) ? snprintf((char*)pl, avail, "[%s/q%u#%" PRIu64 "]",
                                                c->stream_id, (unsigned)queue_id, seq) : 0;
                if (n < 0) n = 0;
                if ((uint32_t)n < avail) memset(pl + n, 0, avail - (uint32_t)n);
                used = (uint32_t)ts_off + RTE_MIN((uint32_t)n, avail);
            }
            seq++;

            if (sw_udp_csum) {
                struct rte_ipv4_hdr *ip4 = (struct rte_ipv4_hdr *)(p + l2_len);
                struct rte_udp_hdr *udp = (struct rte_udp_hdr *)(p + l2_len + l3_len);
                udp->dgram_cksum = csum_udp4(ip4, udp, l4_len + used);
            }
            if (tx_flags) {
                m->ol_flags |= tx_flags;
                m->l2_len = l2_len; m->l3_len = l3_len; m->l4_len = l4_len;
            }
        }

        /* Transmit. v0.5.380 (audit stream-gen T1): use `built`
         * (compacted count of successfully-built mbufs) — NEVER
         * `need`, since need may reference slots we already freed
         * during the NULL-mbuf path.
         *
         * What the card has no room for is offered again. Thrown away, it
         * would always be the end of the burst, so always the same flows of a
         * sweep. Only a card that takes nothing any more (no link) loses it. */
        uint16_t nb = 0;
        uint64_t full_since = 0;
        while (nb < built) {
            uint16_t n = rte_eth_tx_burst(port_id, queue_id, pkts + nb, built - nb);
            nb += n;
            if (n > 0) { full_since = 0; continue; }
            uint64_t now = rte_get_timer_cycles();
            if (full_since == 0) full_since = now;
            else if (now - full_since > (keep_running ? tsc_hz : tsc_hz / 10)) break;
        }
        local_sent += nb;
        for (uint16_t j=nb; j<built; j++){
            if (pkts[j]) rte_pktmbuf_free(pkts[j]);
            local_dropped++;
        }

        /* Publish counters (read by main thread for STAT lines) */
        c->sent = local_sent;
        c->dropped = local_dropped;
    }
    c->sent = local_sent;
    c->dropped = local_dropped;
    c->done = 1;
    return 0;
}

/* The start of this program costs others on the card some packets. So those that
 * are started together are all here before one sends. */
static void wait_for_the_others(const char *stream_id){
    struct pollfd in = { .fd = STDIN_FILENO, .events = POLLIN };
    printf("READY stream=%s\n", stream_id);
    fflush(stdout);
    while (keep_running){
        char word;
        if (poll(&in, 1, 100) <= 0) continue;       /* a signal, or nothing yet */
        if (read(STDIN_FILENO, &word, 1) == 1) return;
        keep_running = 0;                           /* the server has ended */
    }
}

int main(int argc, char **argv){
    int eal_argc = rte_eal_init(argc, argv);
    if (eal_argc < 0){ rte_exit(EXIT_FAILURE, "EAL init failed\n"); }
    argc -= eal_argc; argv += eal_argc;

    struct rte_ether_addr src_mac = {0}, dst_mac = {0};
    uint32_t src_ip = 0, dst_ip = 0;
    uint16_t src_port = 1234, dst_port = 4791;
    int vlan_id = -1, no_udp_csum = 0;
    uint32_t frame_size = 64, burst = 64;
    uint64_t pps = 0, duration_sec = 0;
    uint32_t tx_cores = 1;
    char stream_id[64] = "stream";

    /* Per-flow field randomization. count==0 (default) means "fixed".
     * count>=2 means cycle through that many distinct values starting
     * at the base value. Spirent/Ixia call this a "modifier" — required
     * for hashing/RSS tests where the DUT distributes flows by 5-tuple. */
    uint32_t src_ip_count = 0, dst_ip_count = 0;
    uint32_t src_port_count = 0, dst_port_count = 0;

    /* One-way latency timestamping. RX side decodes via NLAT magic. */
    int enable_timestamps = 0;

    /* Send at a line on the standard input */
    int wait = 0;

    static struct option long_opts[] = {
        {"src-mac",   required_argument, 0, 1},
        {"dst-mac",   required_argument, 0, 2},
        {"src-ip",    required_argument, 0, 3},
        {"dst-ip",    required_argument, 0, 4},
        {"src-port",  required_argument, 0, 5},
        {"dst-port",  required_argument, 0, 6},
        {"vlan",      required_argument, 0, 7},
        {"size",      required_argument, 0, 8},
        {"pps",       required_argument, 0, 9},
        {"duration",  required_argument, 0,10},
        {"stream-id", required_argument, 0,11},
        {"no-udp-csum", no_argument,     0,12},
        {"burst",     required_argument, 0,13},
        {"tx-cores",  required_argument, 0,14},
        /* Field randomization */
        {"src-ip-count",   required_argument, 0, 15},
        {"dst-ip-count",   required_argument, 0, 16},
        {"src-port-count", required_argument, 0, 17},
        {"dst-port-count", required_argument, 0, 18},
        /* Latency timestamping */
        {"enable-timestamps", no_argument,    0, 19},
        {"wait", no_argument, 0, 20},
        {0,0,0,0}
    };
    int opt, idx;
    while((opt=getopt_long(argc, argv, "", long_opts, &idx)) != -1){
        switch(opt){
            case 1: if(parse_mac(optarg,&src_mac)) return invalid("src-mac", optarg); break;
            case 2: if(parse_mac(optarg,&dst_mac)) return invalid("dst-mac", optarg); break;
            case 3: if(inet_pton(AF_INET,optarg,&src_ip)!=1) return invalid("src-ip", optarg); break;
            case 4: if(inet_pton(AF_INET,optarg,&dst_ip)!=1) return invalid("dst-ip", optarg); break;
            case 5: src_port = (uint16_t)number("src-port", optarg, 0, 65535); break;
            case 6: dst_port = (uint16_t)number("dst-port", optarg, 0, 65535); break;
            case 7: vlan_id  = (int)number("vlan", optarg, 0, 4094); break;
            case 8: frame_size = (uint32_t)number("size", optarg, 0, MAX_FRAME);
                    if (frame_size < MIN_FRAME) frame_size = MIN_FRAME;
                    break;
            case 9: pps = number("pps", optarg, 0, 10000000000ULL); break;
            case 10: duration_sec = number("duration", optarg, 0, 1000000000ULL); break;
            case 11: snprintf(stream_id,sizeof(stream_id),"%s",optarg); break;
            case 12: no_udp_csum = 1; break;
            case 13: burst = (uint32_t)number("burst", optarg, 0, UINT32_MAX);
                     if (burst==0) burst=1;
                     if (burst>1024) burst=1024;
                     break;
            case 14: tx_cores = (uint32_t)number("tx-cores", optarg, 0, UINT32_MAX);
                     if (tx_cores==0) tx_cores=1;
                     if (tx_cores>MAX_TX_WORKERS) tx_cores=MAX_TX_WORKERS;
                     break;
            case 15: src_ip_count   = (uint32_t)number("src-ip-count", optarg, 0, UINT32_MAX); break;
            case 16: dst_ip_count   = (uint32_t)number("dst-ip-count", optarg, 0, UINT32_MAX); break;
            case 17: src_port_count = (uint32_t)number("src-port-count", optarg, 0, UINT32_MAX); break;
            case 18: dst_port_count = (uint32_t)number("dst-port-count", optarg, 0, UINT32_MAX); break;
            case 19: enable_timestamps = 1; break;
            case 20: wait = 1; break;
            default: usage(argv[0]); return 1;
        }
    }
    if (src_ip==0 || dst_ip==0){ usage("tx_worker"); return 1; }

    /* Clamp tx_cores to available worker lcores (main + N workers passed via -l) */
    uint32_t total_lcores = rte_lcore_count();
    if (total_lcores < 2){
        rte_exit(EXIT_FAILURE,
                 "Need at least 2 lcores via EAL -l (1 main + at least 1 worker), have %u\n",
                 total_lcores);
    }
    uint32_t worker_lcores = total_lcores - 1;
    if (tx_cores > worker_lcores){
        fprintf(stderr, "[tx_worker] tx-cores=%u clamped to %u available worker lcores\n",
                tx_cores, worker_lcores);
        tx_cores = worker_lcores;
    }

    /* Pick first available port (with EAL -a <BDF> you control which that is) */
    uint16_t port_id = RTE_MAX_ETHPORTS;
    RTE_ETH_FOREACH_DEV(port_id) { break; }
    if (port_id >= RTE_MAX_ETHPORTS || !rte_eth_dev_is_valid_port(port_id))
        rte_exit(EXIT_FAILURE, "No DPDK ports.\n");

    struct rte_eth_dev_info dev_info;
    int dev_info_rc = rte_eth_dev_info_get(port_id, &dev_info);
    if (dev_info_rc != 0) {
        rte_exit(EXIT_FAILURE, "rte_eth_dev_info_get failed: %d\n", dev_info_rc);
    }

    /* Clamp tx_cores to NIC's max TX queues */
    if (tx_cores > dev_info.max_tx_queues){
        fprintf(stderr, "[tx_worker] tx-cores=%u clamped to %u (NIC max_tx_queues)\n",
                tx_cores, dev_info.max_tx_queues);
        tx_cores = dev_info.max_tx_queues;
    }

    /* A worker without a share of the rate would send without a limit. */
    if (pps > 0 && tx_cores > pps) tx_cores = (uint32_t)pps;

    /* Enable HW checksum offloads if present */
    uint64_t want_tx_off = RTE_ETH_TX_OFFLOAD_IPV4_CKSUM | (no_udp_csum ? 0 : RTE_ETH_TX_OFFLOAD_UDP_CKSUM);
    uint64_t tx_off      = dev_info.tx_offload_capa & want_tx_off;

    struct rte_eth_conf port_conf;
    memset(&port_conf, 0, sizeof(port_conf));
    port_conf.txmode.offloads |= tx_off;

    /* Header lengths */
    const uint32_t l2_len = (vlan_id >= 0) ? sizeof(struct rte_ether_hdr)+sizeof(struct rte_vlan_hdr)
                                           : sizeof(struct rte_ether_hdr);
    const uint32_t l3_len = sizeof(struct rte_ipv4_hdr);
    const uint32_t l4_len = sizeof(struct rte_udp_hdr);
    uint32_t payload_len = (frame_size > (l2_len + l3_len + l4_len)) ?
                            frame_size - (l2_len + l3_len + l4_len) : 0;
    const uint32_t hdr_len = l2_len + l3_len + l4_len;

    /* The card must know about frames above 1500 bytes of IP. Newer versions of
     * mlx5 give this MTU to Linux too, so it must not be less than Linux has.
     * mlx5 takes 4 bytes more than its MTU, for a VLAN tag that is there or not:
     * so 1518 bytes, a usual size, change nothing for Linux. */
    const uint32_t l2_room = dev_info.if_index ? sizeof(struct rte_ether_hdr)+sizeof(struct rte_vlan_hdr) : l2_len;
    const uint32_t mtu = frame_size - l2_room;
    if (mtu > RTE_ETHER_MTU) share_mtu(dev_info.if_index);
    int mtu_before = linux_mtu(dev_info.if_index);
    uint32_t port_mtu = RTE_MAX(mtu, (uint32_t)(mtu_before > 0 ? mtu_before : RTE_ETHER_MTU));
    if (dev_info.max_mtu > 0 && port_mtu > dev_info.max_mtu){
        if (mtu > dev_info.max_mtu)
            rte_exit(EXIT_FAILURE, "cannot send frames of %u bytes: this card takes at most %u\n",
                     frame_size, dev_info.max_mtu + l2_room);
        port_mtu = dev_info.max_mtu;
    }
    port_conf.rxmode.mtu = port_mtu;
    note_mtu((int)port_mtu);

    /* Mempool sized for all queues (per-lcore caches reduce contention). A
     * packet has to fit into one buffer; cards count in steps of 1 KB. */
    unsigned mp_size = 8192U * tx_cores;
    if (mp_size < 16384U) mp_size = 16384U;
    uint32_t buf_size = RTE_MBUF_DEFAULT_BUF_SIZE;
    if (frame_size > RTE_MBUF_DEFAULT_DATAROOM - FRAME_EXTRA){
        buf_size = (frame_size + FRAME_EXTRA + 1023) / 1024 * 1024 + RTE_PKTMBUF_HEADROOM;
        mp_size = 4096U + 3072U * tx_cores;     /* full queues, caches and a burst: 1024 + 768 + 1024 */
    }
    struct rte_mempool *mp = rte_pktmbuf_pool_create("mbuf_pool",
        mp_size, 512, 0, (uint16_t)buf_size, rte_eth_dev_socket_id(port_id));
    if (!mp) rte_exit(EXIT_FAILURE, "mbuf_pool: cannot get %u MB of huge pages\n",
                      (unsigned)((uint64_t)mp_size * (buf_size + 256) / 1000000 + 1));

    /* From here on, so that the MTU is put back also when Stop comes early. */
    signal(SIGINT, handle_sigint);
    signal(SIGTERM, handle_sigint);

    /* On a card that Linux uses too (mlx5) a receive queue would take the
     * packets of the port away from Linux, so there is none. The others get one:
     * bnxt refuses to start without, or crashes. */
    const char *step = "";
    uint16_t nb_rxq = dev_info.if_index ? 0 : 1;
    int rc = start_port(port_id, nb_rxq, (uint16_t)tx_cores, &port_conf, &dev_info, mtu, mp, &step);
    if (rc < 0 && nb_rxq == 0){
        struct rte_flow_error no_flows;
        fprintf(stderr, "[tx_worker] no start without a receive queue (%s: %d), trying it with one\n", step, rc);
        rte_flow_isolate(port_id, 1, &no_flows);    /* leaves the packets to Linux, if the driver can */
        /* what comes in must fit into the buffers now */
        port_mtu = RTE_MIN(port_mtu, buf_size - RTE_PKTMBUF_HEADROOM - FRAME_EXTRA);
        port_conf.rxmode.mtu = port_mtu;
        rc = start_port(port_id, 1, (uint16_t)tx_cores, &port_conf, &dev_info, mtu, mp, &step);
    }
    if (rc < 0){
        int refused = !strcmp(step, "set_mtu")
                      || (mtu_before > 0 && mtu_too_small(dev_info.if_index, mtu));
        put_mtu_back(port_id, dev_info.if_index, (int)port_mtu, mtu_before);
        if (refused) rte_exit(EXIT_FAILURE, "cannot send frames of %u bytes: the card refuses them (%s: %d)\n",
                              frame_size, step, rc);
        rte_exit(EXIT_FAILURE, "%s: %d\n", step, rc);
    }

    /* Template buffer (read-only in workers) */
    static uint8_t hdr_template[256];
    if (hdr_len > sizeof(hdr_template)) rte_exit(EXIT_FAILURE, "hdr too large\n");
    memset(hdr_template, 0, hdr_len);

    struct rte_ether_hdr *eth = (struct rte_ether_hdr*)hdr_template;
    eth->src_addr = src_mac;
    eth->dst_addr = dst_mac;
    if (vlan_id >= 0){
        eth->ether_type = rte_cpu_to_be_16(RTE_ETHER_TYPE_VLAN);
        struct rte_vlan_hdr *vh = (struct rte_vlan_hdr*)((uint8_t*)hdr_template + sizeof(*eth));
        vh->vlan_tci = rte_cpu_to_be_16((uint16_t)vlan_id);
        vh->eth_proto = rte_cpu_to_be_16(RTE_ETHER_TYPE_IPV4);
    } else {
        eth->ether_type = rte_cpu_to_be_16(RTE_ETHER_TYPE_IPV4);
    }

    struct rte_ipv4_hdr *ip = (struct rte_ipv4_hdr*)(hdr_template + l2_len);
    ip->version_ihl = (4 << 4) | (sizeof(*ip) / 4);
    ip->total_length = rte_cpu_to_be_16(l3_len + l4_len + payload_len);
    ip->time_to_live = 64;
    ip->next_proto_id = IPPROTO_UDP;
    ip->src_addr = src_ip;
    ip->dst_addr = dst_ip;

    struct rte_udp_hdr *udp = (struct rte_udp_hdr*)(hdr_template + l2_len + l3_len);
    udp->src_port = rte_cpu_to_be_16(src_port);
    udp->dst_port = rte_cpu_to_be_16(dst_port);
    udp->dgram_len = rte_cpu_to_be_16(l4_len + payload_len);

    /* Checksums (template). If HW offload, leave the IP checksum zero and give the
     * card the pseudo header in the UDP one: most cards only add the rest to it. */
    if (tx_off & RTE_ETH_TX_OFFLOAD_IPV4_CKSUM) ip->hdr_checksum = 0; else ip->hdr_checksum = csum_ip4(ip);
    if (no_udp_csum) {
        udp->dgram_cksum = 0;
        tx_off &= ~RTE_ETH_TX_OFFLOAD_UDP_CKSUM;
    } else {
        if (tx_off & RTE_ETH_TX_OFFLOAD_UDP_CKSUM) udp->dgram_cksum = rte_ipv4_phdr_cksum(ip, 0);
        else udp->dgram_cksum = 0;      /* tx_loop does it when the packet is complete */
    }

    /* Build per-worker contexts. Split pps target across workers; remainder spread to first few. */
    static struct tx_worker_ctx ctxs[MAX_TX_WORKERS];
    uint64_t pps_per       = (pps > 0) ? (pps / tx_cores) : 0;
    uint64_t pps_remainder = (pps > 0) ? (pps % tx_cores) : 0;

    for (uint32_t i=0; i<tx_cores; i++){
        struct tx_worker_ctx *c = &ctxs[i];
        memset(c, 0, sizeof(*c));
        c->port_id = port_id;
        c->queue_id = (uint16_t)i;
        c->pps = pps_per + (i < pps_remainder ? 1 : 0);
        /* A burst is at most 1 ms of traffic. */
        c->burst = burst;
        if (c->pps > 0 && c->burst > c->pps / 1000) c->burst = RTE_MAX((uint32_t)(c->pps / 1000), 1U);
        c->limit = (c->pps > 0 && duration_sec > 0) ? c->pps * duration_sec : UINT64_MAX;
        c->workers = tx_cores;
        c->hdr_len = hdr_len;
        c->payload_len = payload_len;
        c->l2_len = l2_len; c->l3_len = l3_len; c->l4_len = l4_len;
        c->tx_off = tx_off;
        c->no_udp_csum = no_udp_csum;
        snprintf(c->stream_id, sizeof(c->stream_id), "%s", stream_id);
        c->hdr_template = hdr_template;
        c->mp = mp;
        /* Field randomization base values + counts. The base values
         * come from the same --src-ip / --dst-ip / --src-port / --dst-port
         * args used to populate hdr_template, so packet 0 of each worker
         * matches the template; packets 1..count-1 cycle through bumped
         * values. */
        c->base_src_ip   = src_ip;       /* already network-byte-order from inet_pton */
        c->base_dst_ip   = dst_ip;
        c->base_src_port = src_port;     /* host order */
        c->base_dst_port = dst_port;
        c->src_ip_count   = src_ip_count;
        c->dst_ip_count   = dst_ip_count;
        c->src_port_count = src_port_count;
        c->dst_port_count = dst_port_count;
        c->enable_timestamps = enable_timestamps;
    }

    uint64_t tsc_hz = rte_get_timer_hz();
    if (tsc_hz == 0) tsc_hz = 1000000ULL;

    /* A card gets its link only some time after its start. */
    uint64_t start_tsc = rte_get_timer_cycles();
    uint64_t last_print = start_tsc;
    int link_down = link_is_down(port_id);
    while (link_down && keep_running){
        uint64_t now = rte_get_timer_cycles();
        if (now - start_tsc >= LINK_WAIT_S * tsc_hz) break;
        if (now - last_print >= tsc_hz){
            print_stat(stream_id, 0, 0, frame_size, pps, ctxs[0].burst, tx_cores, tx_off, link_down, 0);
            last_print = now;
        }
        rte_delay_us_sleep(50000);
        link_down = link_is_down(port_id);
    }

    if (wait) wait_for_the_others(stream_id);

    /* Launch workers on worker lcores (skips main lcore) */
    uint32_t launched = 0;
    unsigned lcore_id;
    RTE_LCORE_FOREACH_WORKER(lcore_id){
        if (launched >= tx_cores) break;
        rc = rte_eal_remote_launch(tx_loop, &ctxs[launched], lcore_id);
        if (rc != 0){
            fprintf(stderr, "[tx_worker] remote_launch worker=%u lcore=%u rc=%d\n",
                    launched, lcore_id, rc);
            keep_running = 0;
            break;
        }
        launched++;
    }
    if (launched == 0){
        fprintf(stderr, "[tx_worker] failed to launch any worker\n");
        keep_running = 0;
    }

    /* Main thread: aggregate stats, enforce duration. With a rate the workers
     * stop by themselves after rate x duration packets, and those that are a
     * bit late get 100 ms more. */
    start_tsc = rte_get_timer_cycles();
    last_print = start_tsc;
    const uint64_t duration_tsc = duration_sec * tsc_hz;
    const uint64_t give_up_tsc  = duration_tsc + (pps > 0 ? tsc_hz / 10 : 0);

    while (keep_running){
        unsigned us = 100000;
        if (duration_sec){
            uint64_t elapsed = rte_get_timer_cycles() - start_tsc;
            uint32_t done = 0;
            for (uint32_t i=0; i<launched; i++) done += ctxs[i].done ? 1 : 0;
            if (elapsed >= give_up_tsc || (elapsed >= duration_tsc && done == launched)) break;
            if (elapsed >= duration_tsc) us = 1000;
            else if (duration_tsc - elapsed < tsc_hz / 10)
                us = (unsigned)((duration_tsc - elapsed) * 1000000ULL / tsc_hz) + 1;
        }
        rte_delay_us_sleep(us);         /* leaves its core to others: it only counts */

        uint64_t now = rte_get_timer_cycles();
        if ((now - last_print) >= tsc_hz){
            /* The card may answer this only after a second, while another program
             * starts on it. The count and its line have to be from the same moment. */
            link_down = link_is_down(port_id);
            now = rte_get_timer_cycles();
            uint64_t s = 0, d = 0;
            for (uint32_t i=0; i<launched; i++){
                s += ctxs[i].sent;
                d += ctxs[i].dropped;
            }
            double seconds = (double)(now - start_tsc) / (double)tsc_hz;
            if (duration_sec && seconds > (double)duration_sec) seconds = (double)duration_sec;
            print_stat(stream_id, s, d, frame_size, pps, ctxs[0].burst, launched, tx_off, link_down,
                       (uint64_t)(seconds * (double)pps));
            last_print = now;

            /* Another DPDK program on this port has ended and put its MTU back. */
            int mtu_now = linux_mtu(dev_info.if_index);
            if (mtu_now > 0 && mtu_now < (int)mtu && rte_eth_dev_set_mtu(port_id, (uint16_t)port_mtu) == 0)
                mtu_before = mtu_now;
        }
    }
    keep_running = 0;

    /* Wait for workers to drain */
    rte_eal_mp_wait_lcore();

    uint64_t total_sent = 0, total_dropped = 0;
    for (uint32_t i=0; i<launched; i++){
        total_sent += ctxs[i].sent;
        total_dropped += ctxs[i].dropped;
    }
    printf("STAT_FINAL stream=%s tx=%" PRIu64 " drop=%" PRIu64 " tx_cores=%u%s\n",
           stream_id, total_sent, total_dropped, launched, link_down ? " link=down" : "");
    fflush(stdout);

    rte_delay_us_block(100000);     /* the card still has the last packets */
    rte_eth_dev_stop(port_id);
    put_mtu_back(port_id, dev_info.if_index, (int)port_mtu, mtu_before);
    rte_eth_dev_close(port_id);
    rte_eal_cleanup();
    return launched > 0 ? 0 : 1;
}
