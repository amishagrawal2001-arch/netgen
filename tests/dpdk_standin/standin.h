/* A stand-in for the part of DPDK that tx_worker.c and rx_worker.c use, so that
 * both can be compiled and run without DPDK and without a card. Names, types
 * and rules are those of DPDK 21.11 to 24.11. See standin.c for the cards. */
#pragma once
#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ---- rte_common.h, rte_config.h ---- */
#define __rte_cache_aligned __attribute__((aligned(64)))
#define __rte_warn_unused_result __attribute__((warn_unused_result))
#define RTE_MIN(a, b) __extension__ ({ __typeof__(a) _a = (a); __typeof__(b) _b = (b); _a < _b ? _a : _b; })
#define RTE_MAX(a, b) __extension__ ({ __typeof__(a) _a = (a); __typeof__(b) _b = (b); _a > _b ? _a : _b; })
#define RTE_MAX_ETHPORTS 32
#define RTE_MAX_LCORE 128
#define RTE_PKTMBUF_HEADROOM 128

/* ---- rte_byteorder.h (for a little endian CPU) ---- */
#define rte_be_to_cpu_16(v) ((uint16_t)__builtin_bswap16(v))
#define rte_be_to_cpu_32(v) ((uint32_t)__builtin_bswap32(v))
#define rte_cpu_to_be_16(v) ((uint16_t)__builtin_bswap16((uint16_t)(v)))
#define rte_cpu_to_be_32(v) ((uint32_t)__builtin_bswap32(v))

/* ---- rte_ether.h, rte_ip.h, rte_udp.h ---- */
#define RTE_ETHER_TYPE_IPV4 0x0800
#define RTE_ETHER_TYPE_VLAN 0x8100
#define RTE_ETHER_MTU 1500
struct rte_ether_addr { uint8_t addr_bytes[6]; } __attribute__((aligned(2)));
struct rte_ether_hdr {
    struct rte_ether_addr dst_addr, src_addr;
    uint16_t ether_type;
} __attribute__((aligned(2)));
struct rte_vlan_hdr { uint16_t vlan_tci, eth_proto; } __attribute__((packed));
struct rte_ipv4_hdr {
    uint8_t version_ihl, type_of_service;
    uint16_t total_length, packet_id, fragment_offset;
    uint8_t time_to_live, next_proto_id;
    uint16_t hdr_checksum;
    uint32_t src_addr, dst_addr;
} __attribute__((packed));
struct rte_udp_hdr { uint16_t src_port, dst_port, dgram_len, dgram_cksum; } __attribute__((packed));
/* As in DPDK: the checksum field must be 0 before, and the length comes from
 * the header, whether the memory is that long or not. */
uint16_t rte_raw_cksum(const void *buf, size_t len);
uint16_t rte_ipv4_cksum(const struct rte_ipv4_hdr *ip);
uint16_t rte_ipv4_phdr_cksum(const struct rte_ipv4_hdr *ip, uint64_t ol_flags);
uint16_t rte_ipv4_udptcp_cksum(const struct rte_ipv4_hdr *ip, const void *l4);

/* ---- rte_cycles.h, rte_memcpy.h ---- */
uint64_t rte_get_timer_hz(void);
uint64_t rte_get_timer_cycles(void);
#define rte_get_tsc_hz rte_get_timer_hz
#define rte_get_tsc_cycles rte_get_timer_cycles
void rte_delay_us_block(unsigned int us);
void rte_delay_us_sleep(unsigned int us);
void rte_pause(void);
#define rte_memcpy memcpy

/* ---- rte_mbuf.h, rte_mempool.h ---- */
#define RTE_MBUF_DEFAULT_DATAROOM 2048
#define RTE_MBUF_DEFAULT_BUF_SIZE (RTE_MBUF_DEFAULT_DATAROOM + RTE_PKTMBUF_HEADROOM)
#define RTE_MBUF_F_TX_UDP_CKSUM (3ULL << 52)
#define RTE_MBUF_F_TX_IP_CKSUM  (1ULL << 54)
#define RTE_MBUF_F_TX_IPV4      (1ULL << 55)
struct rte_mempool;
struct rte_mbuf {
    void *buf_addr;
    uint16_t data_off;
    uint64_t ol_flags;
    uint32_t pkt_len;
    uint16_t data_len, buf_len;
    struct rte_mempool *pool;
    __extension__ struct { uint64_t l2_len:7, l3_len:9, l4_len:8; };
    int in_use;                     /* only here */
};
#define rte_pktmbuf_mtod_offset(m, t, o) ((t)((char *)(m)->buf_addr + (m)->data_off + (o)))
#define rte_pktmbuf_mtod(m, t) rte_pktmbuf_mtod_offset(m, t, 0)
struct rte_mempool *rte_pktmbuf_pool_create(const char *name, unsigned n, unsigned cache_size,
                                            uint16_t priv_size, uint16_t data_room_size, int socket_id);
int rte_pktmbuf_alloc_bulk(struct rte_mempool *pool, struct rte_mbuf **mbufs, unsigned count);
void rte_pktmbuf_free(struct rte_mbuf *m);
char *rte_pktmbuf_append(struct rte_mbuf *m, uint16_t len);

/* ---- rte_eal.h, rte_lcore.h, rte_launch.h ---- */
int rte_eal_init(int argc, char **argv);
int rte_eal_cleanup(void);
void rte_exit(int exit_code, const char *format, ...) __attribute__((noreturn, format(printf, 2, 3)));
unsigned int rte_lcore_count(void);
unsigned int rte_socket_id(void);
unsigned int rte_get_next_lcore(unsigned int i, int skip_main, int wrap);
#define RTE_LCORE_FOREACH_WORKER(i) \
    for (i = rte_get_next_lcore(-1, 1, 0); i < RTE_MAX_LCORE; i = rte_get_next_lcore(i, 1, 0))
typedef int (lcore_function_t)(void *);
int rte_eal_remote_launch(lcore_function_t *f, void *arg, unsigned int worker_id);
void rte_eal_mp_wait_lcore(void);

/* ---- rte_ethdev.h ---- */
#define RTE_ETH_TX_OFFLOAD_IPV4_CKSUM (1ULL << 1)
#define RTE_ETH_TX_OFFLOAD_UDP_CKSUM  (1ULL << 2)
#define RTE_ETH_LINK_UP 1
#define RTE_ETH_RSS_IP  0x0a38cULL
#define RTE_ETH_RSS_TCP 0x10410ULL
#define RTE_ETH_RSS_UDP 0x20820ULL
enum rte_eth_rx_mq_mode { RTE_ETH_MQ_RX_NONE = 0, RTE_ETH_MQ_RX_RSS = 1 };
struct rte_eth_link {
    uint32_t link_speed;
    uint16_t link_duplex:1, link_autoneg:1, link_status:1;
};
struct rte_eth_desc_lim { uint16_t nb_max, nb_min, nb_align; };
struct rte_eth_rxconf { uint64_t offloads; };
struct rte_eth_txconf { uint64_t offloads; };
struct rte_eth_dev_info {
    unsigned int if_index;
    uint16_t min_mtu, max_mtu;
    uint32_t min_rx_bufsize, max_rx_pktlen;
    uint16_t max_rx_queues, max_tx_queues;
    uint64_t rx_offload_capa, tx_offload_capa, flow_type_rss_offloads;
    struct rte_eth_rxconf default_rxconf;
    struct rte_eth_txconf default_txconf;
    struct rte_eth_desc_lim rx_desc_lim, tx_desc_lim;
};
struct rte_eth_conf {
    struct { enum rte_eth_rx_mq_mode mq_mode; uint32_t mtu; uint64_t offloads; } rxmode;
    struct { uint64_t offloads; } txmode;
    struct { struct { uint8_t *rss_key; uint8_t rss_key_len; uint64_t rss_hf; } rss_conf; } rx_adv_conf;
};
struct rte_eth_stats { uint64_t ipackets, opackets, ibytes, obytes, imissed, ierrors, oerrors, rx_nombuf; };
uint16_t rte_eth_dev_count_avail(void);
int rte_eth_dev_is_valid_port(uint16_t port_id);
#define RTE_ETH_FOREACH_DEV(p) for (p = 0; p < rte_eth_dev_count_avail(); p++)
int rte_eth_dev_socket_id(uint16_t port_id);
int rte_eth_dev_info_get(uint16_t port_id, struct rte_eth_dev_info *info) __rte_warn_unused_result;
int rte_eth_dev_configure(uint16_t port_id, uint16_t nb_rx_q, uint16_t nb_tx_q, const struct rte_eth_conf *conf);
int rte_eth_dev_adjust_nb_rx_tx_desc(uint16_t port_id, uint16_t *nb_rx_desc, uint16_t *nb_tx_desc);
int rte_eth_dev_set_mtu(uint16_t port_id, uint16_t mtu);
int rte_eth_rx_queue_setup(uint16_t port_id, uint16_t queue, uint16_t nb_desc, unsigned int socket_id,
                           const struct rte_eth_rxconf *conf, struct rte_mempool *pool);
int rte_eth_tx_queue_setup(uint16_t port_id, uint16_t queue, uint16_t nb_desc, unsigned int socket_id,
                           const struct rte_eth_txconf *conf);
int rte_eth_dev_start(uint16_t port_id);
int rte_eth_dev_stop(uint16_t port_id);
int rte_eth_dev_close(uint16_t port_id);
int rte_eth_promiscuous_enable(uint16_t port_id);
int rte_eth_link_get_nowait(uint16_t port_id, struct rte_eth_link *link) __rte_warn_unused_result;
int rte_eth_stats_get(uint16_t port_id, struct rte_eth_stats *stats);
uint16_t rte_eth_tx_burst(uint16_t port_id, uint16_t queue, struct rte_mbuf **pkts, uint16_t nb_pkts);
uint16_t rte_eth_rx_burst(uint16_t port_id, uint16_t queue, struct rte_mbuf **pkts, uint16_t nb_pkts);

/* ---- rte_flow.h ---- */
struct rte_flow_error { int type; const void *cause; const char *message; };
int rte_flow_isolate(uint16_t port_id, int set, struct rte_flow_error *error);
typedef uint16_t rte_be16_t;
struct rte_tcp_hdr { uint16_t src_port, dst_port; uint32_t sent_seq, recv_ack; uint8_t data_off, tcp_flags;
                     uint16_t rx_win, cksum, tcp_urp; } __attribute__((packed));
struct rte_flow_item_vlan { struct rte_vlan_hdr hdr; };
struct rte_flow_item_ipv4 { struct rte_ipv4_hdr hdr; };
struct rte_flow_item_udp { struct rte_udp_hdr hdr; };
struct rte_flow_item_tcp { struct rte_tcp_hdr hdr; };
enum rte_flow_item_type { RTE_FLOW_ITEM_TYPE_END = 0, RTE_FLOW_ITEM_TYPE_ETH, RTE_FLOW_ITEM_TYPE_VLAN,
                          RTE_FLOW_ITEM_TYPE_IPV4, RTE_FLOW_ITEM_TYPE_UDP, RTE_FLOW_ITEM_TYPE_TCP };
struct rte_flow_item { enum rte_flow_item_type type; const void *spec, *last, *mask; };
enum rte_flow_action_type { RTE_FLOW_ACTION_TYPE_END = 0, RTE_FLOW_ACTION_TYPE_QUEUE, RTE_FLOW_ACTION_TYPE_RSS };
struct rte_flow_action { enum rte_flow_action_type type; const void *conf; };
struct rte_flow_action_queue { uint16_t index; };
struct rte_flow_action_rss { int func; uint32_t level; uint64_t types; uint32_t key_len, queue_num;
                             const uint8_t *key; const uint16_t *queue; };
struct rte_flow_attr { uint32_t group, priority, ingress:1, egress:1, transfer:1, reserved:29; };
struct rte_flow;
struct rte_flow *rte_flow_create(uint16_t port_id, const struct rte_flow_attr *attr, const struct rte_flow_item pattern[],
                                 const struct rte_flow_action actions[], struct rte_flow_error *error);
