/*
 * rx_worker — DPDK receive-side counter accumulator.
 *
 * Operator-driven backstory (srv06, Jun 12 2026):
 *   - tx_worker pumped 24 Mpps from ens2f0np0 via DPDK
 *   - Cable terminated at ens2f1np1 (kernel-bound, mlx5_core)
 *   - Kernel netdev's RX backlog (default 1000) overflowed instantly:
 *       rx_dropped: 250,166,030 packets
 *   - Scapy AF_PACKET sniffer never saw a single one → netgen's
 *     stream rx_count stayed at 0 despite ~250M packets actually
 *     reaching the wire.
 *
 *   The kernel just can't drain that volume. rx_worker bypasses the
 *   kernel and reads frames directly from the PMD's RX queues —
 *   line-rate accurate, zero netdev involvement, hardware-accurate
 *   counters.
 *
 * Design intentionally mirrors tx_worker.c:
 *   - same getopt_long argv parsing style
 *   - same EAL bring-up pattern
 *   - same signal-driven shutdown via volatile sig_atomic_t
 *   - same per-second stdout JSON heartbeats so the netgen launcher
 *     can stream-parse counter updates without IPC magic
 *
 * Filtering:
 *   Default: count EVERY frame the port receives. Optional
 *   --vlan-filter / --dst-port-filter / --src-ip-filter narrow the
 *   match. A card that Linux keeps (NVIDIA) gets them as rules and gives
 *   us only the packets that match, see take_only_ours(). Everywhere else,
 *   and after that once more, they are applied to what came.
 *
 * Output (stdout, one line per second + final summary on exit):
 *
 *   {"ts":1781274320.017,"link":"up","rx_pkts":119600000,
 *    "rx_bytes":119600000000,"rx_dropped":42,"rx_pps":24210812,
 *    "rx_bps":193686496000,"matched_pkts":119599958}
 *
 *   {"final":true,"rx_pkts":...,"rx_bytes":...,"duration_s":5.02}
 *
 * The netgen launcher (utils/dpdk_rx_worker.py) tails stdout and
 * surfaces these in /api/streams/stats so the existing UI works
 * unchanged — DPDK RX just becomes "another stats source".
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <signal.h>
#include <unistd.h>
#include <getopt.h>
#include <time.h>
#include <inttypes.h>
#include <arpa/inet.h>
#include <dirent.h>
#include <fcntl.h>
#include <net/if.h>
#ifdef __linux__
#include <linux/if_packet.h>
#endif
#include <stdarg.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/syscall.h>

#include <rte_eal.h>
#include <rte_ethdev.h>
#include <rte_mbuf.h>
#include <rte_mempool.h>
#include <rte_cycles.h>
#include <rte_ether.h>
#include <rte_ip.h>
#include <rte_udp.h>
#include <rte_tcp.h>
#include <rte_flow.h>

#define MBUF_POOL_SIZE 8191
#define MBUF_CACHE_SIZE 250
#define RX_QUEUE_SIZE 4096
/* When the stream is known to have no long frames there is memory for a queue
 * that lasts longer. Now and then Linux holds all cores for half a millisecond,
 * and at 8 Mpps that is all of RX_QUEUE_SIZE. */
#define LONG_QUEUE_SIZE 16384
#define MORE_BUFFERS 2047     /* than a long queue holds */
#define SHORT_BUFFER 2432     /* bytes of memory for one of its packets */
#define BURST_SIZE 64
#define MAX_RX_QUEUES 16
#define MAX_MTU 9216
#define FRAME_EXTRA 26        /* Ethernet header, two VLAN tags and checksum */
/* For jumbo frames, one in each buffer; cards count in steps of 1 KB. Such a
 * buffer takes a lot of memory, so not many more than the queue holds. */
#define JUMBO_POOL_SIZE 5119
#define JUMBO_ROOM ((MAX_MTU + FRAME_EXTRA + 1023) / 1024 * 1024)
#ifndef SYS_NODES
#define SYS_NODES "/sys/devices/system/node"
#endif
#ifndef SYS_PCI
#define SYS_PCI "/sys/bus/pci/devices"
#endif
#ifndef SYS_NET
#define SYS_NET "/sys/class/net"
#endif

/* With a buffer for each packet a 400G card of NVIDIA takes about 140 Mpps. It
 * can also put small packets behind each other into one buffer, 256 of them with
 * 256 bytes each: that makes 230 Mpps. But then the card itself drops a few
 * thousand packets now and then, also at 90 Mpps, where it can do without. */
#define OWN_BUFFERS_REACH 130000000ULL      /* packets per second */
#define SMALL_FRAME 256
#define SHARED_BUFFERS ",mprq_en=1,rxqs_min_mprq=1,mprq_log_stride_num=8,mprq_log_stride_size=8"
#define SHARED_COPIES 5       /* so many times its queue does the driver allocate */
#define OWN_BUFFERS "NETGEN_RX_OWN_BUFFERS"
static int g_shared = 0;

/* Signal-safe stop flag — same idiom as tx_worker. */
static volatile sig_atomic_t g_stop = 0;
static void on_sig(int sig) { (void)sig; g_stop = 1; }

/* Per-queue counters live in this struct; one per lcore. Aggregated
 * by the main thread for stdout reporting. */
struct rx_counters {
    uint64_t pkts;
    uint64_t bytes;
    uint64_t matched_pkts;   /* passes filter */
    uint64_t matched_bytes;
} __attribute__((aligned(64)));

static struct rx_counters g_counters[MAX_RX_QUEUES];

/* Filter spec (applied per-packet on hot path; keep cheap). */
struct filter {
    int      vlan_id;        /* -1 = any */
    int      dst_port;       /* -1 = any (UDP/TCP) */
    int      src_port;       /* -1 = any */
    uint32_t src_ip_be;      /* 0  = any (network order) */
    uint32_t dst_ip_be;      /* 0  = any (network order) */
    int      l4;             /* 0  = any, else the protocol in the IP header */
};
static struct filter g_filter = {-1, -1, -1, 0, 0, 0};

static int has_filter(void)
{
    return g_filter.vlan_id >= 0 || g_filter.dst_port >= 0 || g_filter.src_port >= 0 ||
           g_filter.src_ip_be || g_filter.dst_ip_be || g_filter.l4;
}

/* Stream id for log prefix — operator correlates with netgen UI. */
static char g_stream_id[64] = "rx";

static void usage(const char *p)
{
    fprintf(stderr,
        "Usage: %s EAL... -- --stream-id STR [--vlan VID] [--dst-port P]\n"
        "                 [--src-port P] [--src-ip A.B.C.D] [--dst-ip A.B.C.D]\n"
        "                 [--duration SEC] [--rx-queues N] [--frame-size BYTES]\n"
        "                 [--rate-pps N] [--l4 udp|tcp|icmp|igmp] [--only-ours]\n", p);
}

/* Apply filter against a single mbuf; return 1 if it matches. Hot
 * path — keep branch count low. */
static inline int packet_matches(struct rte_mbuf *m)
{
    if (!has_filter()) return 1;    /* No filter set → match everything */

    struct rte_ether_hdr *eth = rte_pktmbuf_mtod(m, struct rte_ether_hdr *);
    uint16_t eth_type = rte_be_to_cpu_16(eth->ether_type);
    uint16_t l3_off = sizeof(struct rte_ether_hdr);

    /* VLAN unwrap */
    if (eth_type == RTE_ETHER_TYPE_VLAN) {
        if (g_filter.vlan_id >= 0) {
            struct rte_vlan_hdr *v = (void *)(eth + 1);
            uint16_t vid = rte_be_to_cpu_16(v->vlan_tci) & 0x0FFF;
            if (vid != (uint16_t)g_filter.vlan_id) return 0;
        }
        struct rte_vlan_hdr *v = (void *)(eth + 1);
        eth_type = rte_be_to_cpu_16(v->eth_proto);
        l3_off += sizeof(struct rte_vlan_hdr);
    } else if (g_filter.vlan_id >= 0) {
        /* Filter says VLAN=N but frame has no VLAN tag → no match. */
        return 0;
    }

    if (eth_type != RTE_ETHER_TYPE_IPV4) {
        return 0;   /* Filter checks below all need IPv4. */
    }

    if (m->pkt_len < l3_off + sizeof(struct rte_ipv4_hdr)) return 0;
    struct rte_ipv4_hdr *ip = rte_pktmbuf_mtod_offset(
        m, struct rte_ipv4_hdr *, l3_off);

    if (g_filter.src_ip_be && ip->src_addr != g_filter.src_ip_be) return 0;
    if (g_filter.dst_ip_be && ip->dst_addr != g_filter.dst_ip_be) return 0;
    if (g_filter.l4 && ip->next_proto_id != g_filter.l4) return 0;

    if (g_filter.dst_port >= 0 || g_filter.src_port >= 0) {
        uint16_t l4_off = l3_off + ((ip->version_ihl & 0x0F) * 4);
        if (m->pkt_len < l4_off + 4) return 0;
        /* Both UDP and TCP have src(2) + dst(2) as the first 4 bytes. */
        uint16_t *ports = rte_pktmbuf_mtod_offset(m, uint16_t *, l4_off);
        uint16_t src = rte_be_to_cpu_16(ports[0]);
        uint16_t dst = rte_be_to_cpu_16(ports[1]);
        if (g_filter.src_port >= 0 && src != (uint16_t)g_filter.src_port) return 0;
        if (g_filter.dst_port >= 0 && dst != (uint16_t)g_filter.dst_port) return 0;
    }
    return 1;
}

/* Worker lcore — drains one RX queue continuously. */
static int rx_worker_main(void *arg)
{
    uintptr_t q_idx = (uintptr_t)arg;
    if (q_idx >= MAX_RX_QUEUES) return -1;
    struct rx_counters *c = &g_counters[q_idx];
    struct rte_mbuf *bufs[BURST_SIZE];

    while (!g_stop) {
        uint16_t n = rte_eth_rx_burst(0, q_idx, bufs, BURST_SIZE);
        if (n == 0) {
            /* No packets — yield a touch so we don't spin the
             * core uselessly on idle. Real load: burst returns
             * BURST_SIZE every call. */
            rte_pause();
            continue;
        }
        for (uint16_t i = 0; i < n; i++) {
            c->pkts++;
            c->bytes += bufs[i]->pkt_len;
            if (packet_matches(bufs[i])) {
                c->matched_pkts++;
                c->matched_bytes += bufs[i]->pkt_len;
            }
            rte_pktmbuf_free(bufs[i]);
        }
    }
    return 0;
}

/* Aggregate per-queue counters into one tuple. Called from main
 * lcore — readers don't need locks because workers only ever write
 * monotonically increasing values, and we accept eventual
 * consistency on the per-second heartbeat. */
static void aggregate(uint64_t *pkts, uint64_t *bytes,
                      uint64_t *matched_pkts, uint64_t *matched_bytes,
                      int num_queues)
{
    *pkts = *bytes = *matched_pkts = *matched_bytes = 0;
    for (int i = 0; i < num_queues; i++) {
        *pkts += g_counters[i].pkts;
        *bytes += g_counters[i].bytes;
        *matched_pkts += g_counters[i].matched_pkts;
        *matched_bytes += g_counters[i].matched_bytes;
    }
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

static int g_linux_mtu;     /* before we came, 0 = Linux does not use the card */
static int g_port_mtu;      /* what we asked for */

/* Is it at most half of the free huge pages here? The other half is for the
 * programs that start after this one, first of all the sender. */
static int enough_memory(uint64_t bytes, int percent)
{
    static const unsigned int page_kb[] = {2048, 1048576};
    uint64_t free_bytes = 0;
    int known = 0;
    for (int i = 0; i < 2; i++) {
        char path[256];
        unsigned long long pages;
        snprintf(path, sizeof(path), SYS_NODES "/node%u/hugepages/hugepages-%ukB/free_hugepages",
                 rte_socket_id(), page_kb[i]);
        FILE *f = fopen(path, "r");
        if (!f) continue;
        if (fscanf(f, "%llu", &pages) == 1) {
            free_bytes += pages * page_kb[i] * 1024;
            known = 1;
        }
        fclose(f);
    }
    return !known || bytes <= free_bytes / 100 * percent;
}

/* 0 also when the driver can't tell. */
static int link_is_down(void)
{
    struct rte_eth_link link;
    memset(&link, 0, sizeof(link));
    return rte_eth_link_get_nowait(0, &link) == 0 && link.link_status != RTE_ETH_LINK_UP;
}

/* Linux and DPDK share a card of NVIDIA. When this program takes the whole port,
 * Linux gets nothing while it runs: the devices on it lose their sessions, a
 * stream that Scapy counts looks lost, and nobody reaches the server over it. So
 * it asks the card for the packets of its stream only. The rest goes to Linux. */
#define WHOLE_PORT "NETGEN_RX_WHOLE_PORT"
static int g_only_ours = 0;

static int one_rule(uint8_t l4, uint16_t num_queues, uint64_t rss_hf, struct rte_flow_error *why)
{
    struct rte_flow_item_vlan vlan, vlan_mask;
    struct rte_flow_item_ipv4 ip, ip_mask;
    struct rte_flow_item_udp udp, udp_mask;     /* the ports of TCP are at the same place */
    struct rte_flow_item_tcp tcp, tcp_mask;
    memset(&vlan, 0, sizeof(vlan)); memset(&vlan_mask, 0, sizeof(vlan_mask));
    memset(&ip, 0, sizeof(ip)); memset(&ip_mask, 0, sizeof(ip_mask));
    memset(&udp, 0, sizeof(udp)); memset(&udp_mask, 0, sizeof(udp_mask));
    memset(&tcp, 0, sizeof(tcp)); memset(&tcp_mask, 0, sizeof(tcp_mask));

    struct rte_flow_item items[5];
    memset(items, 0, sizeof(items));
    int n = 0;
    items[n++].type = RTE_FLOW_ITEM_TYPE_ETH;
    if (g_filter.vlan_id >= 0) {
        vlan.hdr.vlan_tci = rte_cpu_to_be_16((uint16_t)g_filter.vlan_id);
        vlan_mask.hdr.vlan_tci = rte_cpu_to_be_16(0x0FFF);
        items[n].type = RTE_FLOW_ITEM_TYPE_VLAN;
        items[n].spec = &vlan;
        items[n++].mask = &vlan_mask;
    }
    ip.hdr.src_addr = g_filter.src_ip_be;
    ip.hdr.dst_addr = g_filter.dst_ip_be;
    ip_mask.hdr.src_addr = g_filter.src_ip_be ? 0xFFFFFFFF : 0;
    ip_mask.hdr.dst_addr = g_filter.dst_ip_be ? 0xFFFFFFFF : 0;
    const int has_ports = l4 == IPPROTO_UDP || l4 == IPPROTO_TCP;
    if (l4 && !has_ports) {
        ip.hdr.next_proto_id = l4;
        ip_mask.hdr.next_proto_id = 0xFF;
    }
    items[n].type = RTE_FLOW_ITEM_TYPE_IPV4;
    items[n].spec = &ip;
    items[n++].mask = &ip_mask;
    if (has_ports) {
        rte_be16_t from = 0, to = 0, from_mask = 0, to_mask = 0;
        if (g_filter.src_port >= 0) {
            from = rte_cpu_to_be_16((uint16_t)g_filter.src_port);
            from_mask = 0xFFFF;
        }
        if (g_filter.dst_port >= 0) {
            to = rte_cpu_to_be_16((uint16_t)g_filter.dst_port);
            to_mask = 0xFFFF;
        }
        udp.hdr.src_port = tcp.hdr.src_port = from;
        udp.hdr.dst_port = tcp.hdr.dst_port = to;
        udp_mask.hdr.src_port = tcp_mask.hdr.src_port = from_mask;
        udp_mask.hdr.dst_port = tcp_mask.hdr.dst_port = to_mask;
        const int is_udp = l4 == IPPROTO_UDP;
        items[n].type = is_udp ? RTE_FLOW_ITEM_TYPE_UDP : RTE_FLOW_ITEM_TYPE_TCP;
        items[n].spec = is_udp ? (const void *)&udp : (const void *)&tcp;
        items[n++].mask = is_udp ? (const void *)&udp_mask : (const void *)&tcp_mask;
    }
    items[n].type = RTE_FLOW_ITEM_TYPE_END;

    uint16_t queues[MAX_RX_QUEUES];
    for (uint16_t q = 0; q < num_queues; q++) queues[q] = q;
    struct rte_flow_action_queue one = {.index = 0};
    struct rte_flow_action_rss all;
    memset(&all, 0, sizeof(all));
    all.types = rss_hf;
    all.queue_num = num_queues;
    all.queue = queues;
    const int several = num_queues > 1 && rss_hf;
    struct rte_flow_action actions[2];
    memset(actions, 0, sizeof(actions));
    actions[0].type = several ? RTE_FLOW_ACTION_TYPE_RSS : RTE_FLOW_ACTION_TYPE_QUEUE;
    actions[0].conf = several ? (const void *)&all : (const void *)&one;
    actions[1].type = RTE_FLOW_ACTION_TYPE_END;

    /* Of two streams the one that is described closer gets its packets: when
     * they differ by a port that the other one leaves open. 0 comes first. */
    struct rte_flow_attr attr;
    memset(&attr, 0, sizeof(attr));
    attr.ingress = 1;
    attr.priority = 3 - (g_filter.vlan_id >= 0) - (g_filter.src_port >= 0) - (g_filter.dst_port >= 0);
    if (rte_flow_create(0, &attr, items, actions, why)) return 0;
    attr.priority = 0;          /* a card with fewer of them */
    return rte_flow_create(0, &attr, items, actions, why) ? 0 : -1;
}

/* After the start of the port */
static int take_only_ours(uint16_t num_queues, uint64_t rss_hf)
{
    struct rte_flow_error why;
    memset(&why, 0, sizeof(why));
    const int ports = g_filter.src_port >= 0 || g_filter.dst_port >= 0;
    int rc;
    if (g_filter.l4 || !ports) {
        rc = one_rule((uint8_t)g_filter.l4, num_queues, rss_hf, &why);
    } else {
        rc = one_rule(IPPROTO_UDP, num_queues, rss_hf, &why);
        if (rc == 0) rc = one_rule(IPPROTO_TCP, num_queues, rss_hf, &why);
    }
    if (rc != 0)
        fprintf(stderr, "the card takes no rule for the stream: %s\n",
                why.message ? why.message : "no reason given");
    return rc;
}

/* Packets for another MAC address are counted too. With rules of our own the
 * driver does not ask for them, so Linux does, until this program has ended. */
static void hear_every_address(unsigned int if_index)
{
#ifdef PACKET_MR_PROMISC
    int s = socket(AF_PACKET, SOCK_RAW, 0);     /* 0: it gets no packets itself */
    struct packet_mreq all;
    memset(&all, 0, sizeof(all));
    all.mr_ifindex = (int)if_index;
    all.mr_type = PACKET_MR_PROMISC;
    if (s < 0 || setsockopt(s, SOL_PACKET, PACKET_ADD_MEMBERSHIP, &all, sizeof(all)) != 0)
        fprintf(stderr, "packets for other MAC addresses may not be counted\n");
#else
    (void)if_index;
#endif
}

/* Configure and start port 0 for packets up to `mtu`. */
static int start_port(const struct rte_eth_dev_info *info, uint16_t num_queues, uint16_t nb_rxd,
                      uint64_t rss_hf, uint16_t mtu, struct rte_mempool *mp)
{
    struct rte_eth_conf port_conf = {0};
    port_conf.rxmode.mq_mode = rss_hf ? RTE_ETH_MQ_RX_RSS : RTE_ETH_MQ_RX_NONE;
    port_conf.rxmode.mtu = mtu;
    port_conf.rx_adv_conf.rss_conf.rss_hf = rss_hf;
    g_port_mtu = mtu;

    /* bnxt does not start without a send queue. mlx5 does. */
    uint16_t tx_queues = info->if_index ? 0 : 1;
    if (rte_eth_dev_configure(0, num_queues, tx_queues, &port_conf) < 0) {
        fprintf(stderr, "eth_dev_configure failed\n");
        return -1;
    }
    uint16_t nb_txd = 512;
    if (rte_eth_dev_adjust_nb_rx_tx_desc(0, &nb_rxd, &nb_txd) < 0) {
        fprintf(stderr, "adjust_nb_rx_tx_desc failed\n");
        return -1;
    }
    /* mlx5 throws away what is longer than the MTU of Linux. Only newer
     * versions of it have set that in rte_eth_dev_configure(). */
    int now = linux_mtu(info->if_index);
    if (now > 0 && now < mtu && rte_eth_dev_set_mtu(0, mtu) != 0)
        fprintf(stderr, "the port keeps MTU %d: longer packets are not counted\n", now);

    for (uint16_t q = 0; q < num_queues; q++) {
        if (rte_eth_rx_queue_setup(0, q, nb_rxd, rte_socket_id(), NULL, mp) < 0) {
            fprintf(stderr, "rx_queue_setup(q=%d) failed\n", q);
            return -1;
        }
    }
    if (tx_queues && rte_eth_tx_queue_setup(0, 0, nb_txd, rte_socket_id(), NULL) < 0) {
        fprintf(stderr, "tx_queue_setup failed\n");
        return -1;
    }
    if (rte_eth_dev_start(0) < 0) {
        fprintf(stderr, "eth_dev_start failed\n");
        return -1;
    }
    return 0;
}

/* Before DPDK starts, for that is when it reads what the card shall do. */
static void ask_for_shared_buffers(int argc, char **argv)
{
    static char card[256];
    char path[256], driver[256];
    int at = 0, size = 0;
    unsigned long long rate = 0;
    for (int i = 1; i + 1 < argc; i++) {
        if (strcmp(argv[i], "-a") == 0) at = i + 1;
        if (strcmp(argv[i], "--frame-size") == 0) size = atoi(argv[i + 1]);
        if (strcmp(argv[i], "--rate-pps") == 0) rate = strtoull(argv[i + 1], NULL, 10);
    }
    if (getenv(OWN_BUFFERS) || !at || size <= 0 || size > SMALL_FRAME || strchr(argv[at], ',')) return;
    if (rate <= OWN_BUFFERS_REACH) return;
    snprintf(path, sizeof(path), SYS_PCI "/%s/driver", argv[at]);
    ssize_t len = readlink(path, driver, sizeof(driver) - 1);
    if (len < 0) return;
    driver[len] = 0;
    if (!strstr(driver, "mlx5")) return;
    if (snprintf(card, sizeof(card), "%s" SHARED_BUFFERS, argv[at]) >= (int)sizeof(card)) return;
    argv[at] = card;
    g_shared = 1;
}

/* What DPDK has locked would stay so in the program that comes next, which then
 * ended with "Cannot init memzone". */
static void close_files_at_exec(void)
{
    DIR *dir = opendir("/dev/fd");
    if (!dir) return;
    for (struct dirent *e; (e = readdir(dir));)
        if (atoi(e->d_name) > STDERR_FILENO) fcntl(atoi(e->d_name), F_SETFD, FD_CLOEXEC);
    closedir(dir);
}

static int start_again(char **argv, const char *name, const char *how)
{
    fprintf(stderr, "starting again with %s\n", how);
    rte_eth_dev_close(0);
    rte_eal_cleanup();
    setenv(name, "1", 1);
    close_files_at_exec();
    execv("/proc/self/exe", argv);
    execv(argv[0], argv);
    perror("could not start again");
    return 1;
}

/* An older card, or too little memory. */
static int with_own_buffers(char **argv)
{
    return start_again(argv, OWN_BUFFERS, "a buffer for each packet");
}

int main(int argc, char **argv)
{
    char **first_argv = calloc((size_t)argc + 1, sizeof(*argv));
    if (!first_argv) return 1;
    memcpy(first_argv, argv, (size_t)argc * sizeof(*argv));
    ask_for_shared_buffers(argc, argv);
    int eal_args = rte_eal_init(argc, argv);
    if (eal_args < 0) {
        if (g_shared) return with_own_buffers(first_argv);
        fprintf(stderr, "EAL init failed\n");
        return 1;
    }
    argc -= eal_args;
    argv += eal_args;

    /* Skip the `--` separator if present. */
    if (argc > 1 && strcmp(argv[1], "--") == 0) {
        argc--;
        argv++;
    }

    uint32_t duration_s = 0;
    int num_queues = 1;
    int frame_size = 0;         /* of the stream with its checksum, 0 = not known */
    int never_all = 0;          /* the server is reached over this card */

    static struct option opts[] = {
        {"stream-id",       required_argument, 0, 1},
        {"vlan",            required_argument, 0, 2},
        {"dst-port",        required_argument, 0, 3},
        {"src-port",        required_argument, 0, 4},
        {"src-ip",          required_argument, 0, 5},
        {"dst-ip",          required_argument, 0, 6},
        {"duration",        required_argument, 0, 7},
        {"rx-queues",       required_argument, 0, 8},
        {"frame-size",      required_argument, 0, 9},
        {"rate-pps",        required_argument, 0, 10},
        {"l4",              required_argument, 0, 11},
        {"only-ours",       no_argument,       0, 12},
        {"help",            no_argument,       0, 'h'},
        {0, 0, 0, 0}
    };
    int c;
    while ((c = getopt_long(argc, argv, "h", opts, NULL)) != -1) {
        switch (c) {
        case 1: strncpy(g_stream_id, optarg, sizeof(g_stream_id) - 1); break;
        case 2: g_filter.vlan_id = atoi(optarg); break;
        case 3: g_filter.dst_port = atoi(optarg); break;
        case 4: g_filter.src_port = atoi(optarg); break;
        case 5:
            if (inet_pton(AF_INET, optarg, &g_filter.src_ip_be) != 1) {
                fprintf(stderr, "bad --src-ip: %s\n", optarg);
                return 1;
            }
            break;
        case 6:
            if (inet_pton(AF_INET, optarg, &g_filter.dst_ip_be) != 1) {
                fprintf(stderr, "bad --dst-ip: %s\n", optarg);
                return 1;
            }
            break;
        case 7: duration_s = (uint32_t)atoi(optarg); break;
        case 8: num_queues = atoi(optarg);
                if (num_queues < 1) num_queues = 1;
                if (num_queues > MAX_RX_QUEUES) num_queues = MAX_RX_QUEUES;
                break;
        case 9: frame_size = atoi(optarg); break;
        case 10: break;         /* ask_for_shared_buffers() has read it */
        case 11:
            g_filter.l4 = strcmp(optarg, "udp") == 0 ? IPPROTO_UDP :
                          strcmp(optarg, "tcp") == 0 ? IPPROTO_TCP :
                          strcmp(optarg, "icmp") == 0 ? IPPROTO_ICMP :
                          strcmp(optarg, "igmp") == 0 ? IPPROTO_IGMP : 0;
            break;
        case 12: never_all = 1; break;
        case 'h':
        default: usage(argv[0]); return c == 'h' ? 0 : 1;
        }
    }

    uint16_t nb_ports = rte_eth_dev_count_avail();
    if (nb_ports == 0) {
        fprintf(stderr, "no DPDK-attached port available — "
                "is the iface vfio-bound / bifurcated mode set up?\n");
        return 1;
    }

    struct rte_eth_dev_info dev_info;
    if (rte_eth_dev_info_get(0, &dev_info) != 0) {
        fprintf(stderr, "eth_dev_info_get failed\n");
        return 1;
    }

    /* Before the port is configured */
    struct rte_flow_error why;
    memset(&why, 0, sizeof(why));
    if (dev_info.if_index && has_filter() && !getenv(WHOLE_PORT))
        g_only_ours = rte_flow_isolate(0, 1, &why) == 0;
    if (never_all && dev_info.if_index && !g_only_ours) {
        fprintf(stderr, "failed: this card gives DPDK all packets or none, and Linux needs it\n");
        rte_eth_dev_close(0);
        rte_eal_cleanup();
        return 1;
    }

    /* Ask only for what the card can do. A queue that no core reads would lose
     * its packets, and without RSS all of them come to the first queue. */
    uint64_t rss_hf = (RTE_ETH_RSS_IP | RTE_ETH_RSS_UDP | RTE_ETH_RSS_TCP)
                      & dev_info.flow_type_rss_offloads;
    int asked = num_queues;
    num_queues = RTE_MIN(num_queues, (int)dev_info.max_rx_queues);
    num_queues = RTE_MIN(num_queues, (int)rte_lcore_count() - 1);
    if (num_queues < 1) {
        fprintf(stderr, "need at least 2 lcores (-l) and a card that can receive\n");
        return 1;
    }
    if (rss_hf == 0) num_queues = 1;

    /* Mempool sized for the burst + queue depth, with room for jumbo frames
     * when the card can take them and there is enough memory. For a stream that
     * has such frames, fewer queues are better than none of it counted. */
    g_linux_mtu = linux_mtu(dev_info.if_index);
    const int usual_mtu = RTE_MIN((int)dev_info.max_mtu, RTE_ETHER_MTU);
    const uint64_t jumbo_queue = (uint64_t)JUMBO_POOL_SIZE * (JUMBO_ROOM + 512);
    const int is_long = frame_size - 18 - (g_filter.vlan_id >= 0 ? 4 : 0) > RTE_ETHER_MTU;
    while (is_long && num_queues > 1 && !enough_memory(jumbo_queue * num_queues, 50)) num_queues--;
    if (num_queues == 1) rss_hf = 0;
    if (num_queues != asked)
        fprintf(stderr, "rx-queues=%d clamped to %d\n", asked, num_queues);
    int mtu = RTE_MAX(MAX_MTU, g_linux_mtu);
    mtu = RTE_MIN(mtu, (int)dev_info.max_mtu);
    mtu = RTE_MIN(mtu, JUMBO_ROOM - FRAME_EXTRA);
    int second_mtu = RTE_MAX(usual_mtu, g_linux_mtu);       /* if the first fails */
    second_mtu = RTE_MIN(second_mtu, mtu);
    struct rte_mempool *mp = NULL;
    uint16_t queue_size = RX_QUEUE_SIZE;
    const int is_short = frame_size > 0 && !is_long;
    const int shortest = g_shared ? RX_QUEUE_SIZE : 2 * RX_QUEUE_SIZE;
    for (int size = LONG_QUEUE_SIZE; is_short && !mp && size >= shortest; size /= 2) {
        unsigned int buffers = (unsigned int)(size + MORE_BUFFERS) * num_queues;
        uint64_t bytes = (uint64_t)buffers * SHORT_BUFFER;
        if (g_shared) bytes += (uint64_t)size * num_queues * SMALL_FRAME * SHARED_COPIES;
        if (!enough_memory(bytes, g_shared ? 60 : 50)) continue;
        mp = rte_pktmbuf_pool_create("rxmbuf_short", buffers, MBUF_CACHE_SIZE,
                                     0, RTE_MBUF_DEFAULT_BUF_SIZE, rte_socket_id());
        queue_size = mp ? (uint16_t)size : RX_QUEUE_SIZE;
    }
    if (g_shared && !mp) return with_own_buffers(first_argv);
    if (mp) {
        mtu = second_mtu = usual_mtu;
    } else if (mtu > usual_mtu) {
        if (enough_memory(jumbo_queue * num_queues, 50))
            mp = rte_pktmbuf_pool_create(
                "rxmbuf_jumbo", JUMBO_POOL_SIZE * num_queues, MBUF_CACHE_SIZE,
                0, JUMBO_ROOM + RTE_PKTMBUF_HEADROOM, rte_socket_id());
        if (!mp) fprintf(stderr, "too few free huge pages for long frames\n");
    }
    if (!mp) {
        mtu = second_mtu = usual_mtu;
        mp = rte_pktmbuf_pool_create(
            "rxmbuf", MBUF_POOL_SIZE * num_queues, MBUF_CACHE_SIZE,
            0, RTE_MBUF_DEFAULT_BUF_SIZE, rte_socket_id());
    }
    if (!mp) {
        fprintf(stderr, "mempool create failed\n");
        return 1;
    }

    /* Signal handlers — SIGINT/SIGTERM stop cleanly so the launcher
     * gets the final summary line, and Linux its MTU back. */
    signal(SIGINT,  on_sig);
    signal(SIGTERM, on_sig);

    /* RX-only, and we see every frame regardless of dst MAC. */
    if (mtu > usual_mtu) share_mtu(dev_info.if_index);
    note_mtu(mtu);
    int rc = start_port(&dev_info, num_queues, queue_size, rss_hf, (uint16_t)mtu, mp);
    if (rc < 0 && second_mtu < mtu) {
        put_mtu_back(0, dev_info.if_index, g_port_mtu, g_linux_mtu);
        mtu = second_mtu;
        if (mtu > usual_mtu) share_mtu(dev_info.if_index);
        note_mtu(mtu);
        rc = start_port(&dev_info, num_queues, queue_size, rss_hf, (uint16_t)mtu, mp);
    }
    if (rc < 0) {
        put_mtu_back(0, dev_info.if_index, g_port_mtu, g_linux_mtu);
        return g_shared ? with_own_buffers(first_argv) : 1;
    }
    if (mtu <= RTE_ETHER_MTU && !is_short)
        fprintf(stderr, "frames above 1518 bytes are not counted\n");
    if (!g_only_ours) {
        rte_eth_promiscuous_enable(0);
    } else {
        hear_every_address(dev_info.if_index);
        if (take_only_ours((uint16_t)num_queues, rss_hf) != 0) {
            rte_eth_dev_stop(0);
            put_mtu_back(0, dev_info.if_index, g_port_mtu, g_linux_mtu);
            return start_again(first_argv, WHOLE_PORT, "all packets of the port");
        }
    }
    if (dev_info.if_index)
        fprintf(stderr, "rx_worker[%s] takes %s\n", g_stream_id,
                g_only_ours ? "only its own packets" : "all packets of the port");

    /* Launch worker per RX queue on dedicated lcores. */
    unsigned int lcore = rte_get_next_lcore(-1, 1, 0);
    int launched = 0;
    for (int q = 0; q < num_queues; q++) {
        if (lcore == RTE_MAX_LCORE) {
            fprintf(stderr, "ran out of lcores; got %d of %d\n",
                    launched, num_queues);
            num_queues = launched;
            break;
        }
        rte_eal_remote_launch(rx_worker_main, (void *)(uintptr_t)q, lcore);
        launched++;
        lcore = rte_get_next_lcore(lcore, 1, 0);
    }
    /* A card gets its link only some time after its start, and before that it
     * receives nothing: the server waits with the sender. It reads this line. */
    int link_down = link_is_down();
    fprintf(stderr, "rx_worker[%s] launched %d queue worker(s) on port 0, link=%s\n",
            g_stream_id, launched, link_down ? "down" : "up");

    /* Stdout heartbeat loop. Emit one JSON line per second; the
     * launcher tails this and updates stream stats. */
    uint64_t prev_pkts = 0, prev_bytes = 0;
    uint64_t start_tsc = rte_get_tsc_cycles();
    uint64_t tsc_hz = rte_get_tsc_hz();
    time_t start_t = time(NULL);

    while (!g_stop) {
        if (!link_down) sleep(1);
        for (int i = 0; link_down && i < 20 && !g_stop; i++) {
            usleep(50000);
            link_down = link_is_down();
            if (!link_down) fprintf(stderr, "rx_worker[%s] link=up\n", g_stream_id);
        }
        if (g_stop) break;
        link_down = link_is_down();
        struct timespec now;
        clock_gettime(CLOCK_REALTIME, &now);
        uint64_t pkts, bytes, matched_pkts, matched_bytes;
        aggregate(&pkts, &bytes, &matched_pkts, &matched_bytes, num_queues);

        /* xstats: lift dropped/imissed for the operator. */
        struct rte_eth_stats es;
        memset(&es, 0, sizeof(es));
        rte_eth_stats_get(0, &es);

        uint64_t d_pkts = pkts - prev_pkts;
        uint64_t d_bytes = bytes - prev_bytes;
        prev_pkts = pkts; prev_bytes = bytes;

        printf("{\"ts\":%lld.%03ld,\"stream_id\":\"%s\",\"link\":\"%s\","
               "\"rx_pkts\":%" PRIu64 ","
               "\"rx_bytes\":%" PRIu64 ","
               "\"rx_pps\":%" PRIu64 ","
               "\"rx_bps\":%" PRIu64 ","
               "\"matched_pkts\":%" PRIu64 ","
               "\"matched_bytes\":%" PRIu64 ","
               "\"hw_imissed\":%" PRIu64 ","
               "\"hw_ierrors\":%" PRIu64 ","
               "\"hw_rx_nombuf\":%" PRIu64 "}\n",
               (long long)now.tv_sec, now.tv_nsec / 1000000, g_stream_id,
               link_down ? "down" : "up",
               pkts, bytes, d_pkts, d_bytes * 8,
               matched_pkts, matched_bytes,
               es.imissed, es.ierrors, es.rx_nombuf);
        fflush(stdout);

        if (duration_s > 0 && (time(NULL) - start_t) >= (time_t)duration_s) {
            g_stop = 1;
        }
    }

    /* Wait for workers to drain before computing the final. */
    rte_eal_mp_wait_lcore();

    uint64_t pkts, bytes, matched_pkts, matched_bytes;
    aggregate(&pkts, &bytes, &matched_pkts, &matched_bytes, num_queues);
    double elapsed = (double)(rte_get_tsc_cycles() - start_tsc) / tsc_hz;

    struct rte_eth_stats final_es;
    memset(&final_es, 0, sizeof(final_es));
    rte_eth_stats_get(0, &final_es);

    printf("{\"final\":true,\"stream_id\":\"%s\","
           "\"rx_pkts\":%" PRIu64 ","
           "\"rx_bytes\":%" PRIu64 ","
           "\"matched_pkts\":%" PRIu64 ","
           "\"matched_bytes\":%" PRIu64 ","
           "\"duration_s\":%.3f,"
           "\"hw_imissed\":%" PRIu64 ","
           "\"hw_ierrors\":%" PRIu64 ","
           "\"hw_rx_nombuf\":%" PRIu64 "}\n",
           g_stream_id, pkts, bytes, matched_pkts, matched_bytes, elapsed,
           final_es.imissed, final_es.ierrors, final_es.rx_nombuf);
    fflush(stdout);

    rte_eth_dev_stop(0);
    put_mtu_back(0, dev_info.if_index, g_port_mtu, g_linux_mtu);
    rte_eth_dev_close(0);
    rte_eal_cleanup();
    return 0;
}
