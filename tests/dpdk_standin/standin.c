/* See standin.h. One port; threads instead of CPU cores. These variables of the
 * environment say what the card is like and what happens to it:
 *
 *  CARD=mlx5     Linux uses the card too, and its MTU counts. The card does the
 *                whole checksum. Starts without receive or send queues.
 *  CARD=bnxt     Only for DPDK. Fewer kinds of RSS. Without a receive and a send
 *                queue it does not start, and newer drivers divide by zero.
 *  CARD=intel    Only for DPDK. For UDP it adds to what is in the checksum field.
 *  CARD=plain    No checksums, no RSS, 1024 descriptors, no change of the MTU.
 *  CARD_QUEUES=n  CARD_MAX_MTU=n     what the card has at most
 *  CARD_LINUX_MTU=n    what Linux has set (mlx5)
 *  CARD_VLAN_MTU=n     a VLAN lies on it, which goes down with it, not up
 *  CARD_OLD_MLX5=1     as before 24.07: rte_eth_dev_configure() leaves that alone
 *  CARD_MTU_LOST=s     after so many seconds another program sets it back
 *  CARD_KEEPS_MTU=1    a change of the MTU fails
 *  CARD_MTU_FILE=f     holds the MTU of Linux, for several programs on one port
 *  CARD_NEEDS_RXQ=1    it does not start without a receive queue
 *  CARD_MEMORY_MB=n    huge pages for packet buffers
 *  CARD_NO_SHARING=1   it can't put several packets into one buffer
 *  CARD_NO_ISOLATE=1   it gives DPDK all packets or none (mlx5)
 *  CARD_NO_RULES=1     it takes no rule for some of them
 *  CARD_PRIORITIES=n   and has only so many for the rules, else 4
 *  CARD_GBPS=n         speed of the line, else endless
 *  CARD_FREES=n        it gives back send descriptors in groups of n
 *  CARD_LINK_AFTER=s   the link comes up so many seconds after the start, what
 *                      arrives before that is lost
 *  CARD_LINK_SLOW=s    the third question for the link takes so many seconds
 *  CARD_FULL_AFTER=s   after so many seconds it takes no more frames to send
 *  CARD_TX=file        gets the sent frames with their times (pcap)
 *  CARD_RX=file        frames that arrive (pcap), CARD_RX_PPS=n of them a second
 *  CARD_LOG=file       gets what the program did, one line each
 *
 *  CARD_CLOCK=own      Time passes only while all threads wait, so the result
 *                      is the same on a busy computer, and there at once. Then:
 *  CARD_STOP_AFTER=s   gets a signal so many seconds after the start: CARD_SIGNAL=n
 *  CARD_PAUSE_AT=s     no thread runs for a second, or for CARD_PAUSE=s
 */
#define _GNU_SOURCE
#include "standin.h"
#include <net/if.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <sys/file.h>
#include <stdarg.h>
#include <sys/ioctl.h>
#include <time.h>

static double setting(const char *name, double otherwise)
{
    const char *v = getenv(name);
    return v && *v ? atof(v) : otherwise;
}

static FILE *log_file;
#define LOG(...) do { if (log_file) { fprintf(log_file, __VA_ARGS__); fputc('\n', log_file); fflush(log_file); } } while (0)

static void wrong(const char *what)
{
    LOG("WRONG %s", what);
    fprintf(stderr, "STANDIN: %s\n", what);
    abort();
}

/* ---- time, in nanoseconds ---- */
static uint64_t started;        /* the port */
static uint64_t now_own = 1000000000ULL, wake_at[RTE_MAX_LCORE], stop_at, pause_at;
static int own_clock = -1, awake = 1;       /* threads that do not wait */
static pthread_mutex_t clock_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t clock_moved = PTHREAD_COND_INITIALIZER;

/* On to `t`, or to what happens before. Wakes the threads whose time has come. */
static void clock_to(uint64_t t)
{
    if (stop_at) t = RTE_MIN(t, RTE_MAX(stop_at, now_own));
    if (pause_at) t = RTE_MIN(t, RTE_MAX(pause_at, now_own));
    for (int i = 0; i < RTE_MAX_LCORE; i++) if (wake_at[i]) t = RTE_MIN(t, RTE_MAX(wake_at[i], now_own));
    now_own = RTE_MAX(now_own, t);
    if (pause_at && now_own >= pause_at) { pause_at = 0; now_own += (uint64_t)(setting("CARD_PAUSE", 1) * 1e9); }
    if (stop_at && now_own >= stop_at) { stop_at = 0; raise((int)setting("CARD_SIGNAL", SIGINT)); }
    for (int i = 0; i < RTE_MAX_LCORE; i++) if (wake_at[i] && wake_at[i] <= now_own) { wake_at[i] = 0; awake++; }
    pthread_cond_broadcast(&clock_moved);
}
static void falls_asleep(void)
{
    awake--;
    for (int i = 0; i < RTE_MAX_LCORE; i++)
        while (!awake && wake_at[i]) clock_to(UINT64_MAX);
}
static void clock_starts(void)
{
    double stop = setting("CARD_STOP_AFTER", 0), pause = setting("CARD_PAUSE_AT", 0);
    if (stop > 0) stop_at = started + (uint64_t)(stop * 1e9);
    if (pause > 0) pause_at = started + (uint64_t)(pause * 1e9);
}

uint64_t rte_get_timer_hz(void) { return 1000000000ULL; }
uint64_t rte_get_timer_cycles(void)
{
    if (own_clock < 0) own_clock = getenv("CARD_CLOCK") != NULL;
    if (own_clock) {
        pthread_mutex_lock(&clock_lock);
        clock_to(now_own + 20);
        uint64_t t = now_own;
        pthread_mutex_unlock(&clock_lock);
        return t;
    }
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000ULL + (uint64_t)t.tv_nsec;
}
static __thread int me;         /* 0 is main */
static void sleep_until(uint64_t t)
{
    pthread_mutex_lock(&clock_lock);
    if (t > now_own) {
        wake_at[me] = t;
        falls_asleep();
        while (wake_at[me]) pthread_cond_wait(&clock_moved, &clock_lock);
    }
    pthread_mutex_unlock(&clock_lock);
}
void rte_delay_us_block(unsigned int us)
{
    uint64_t now, end = rte_get_timer_cycles() + us * 1000ULL;
    if (own_clock) { sleep_until(end); return; }
    while ((now = rte_get_timer_cycles()) < end)
        if (end - now > 1500000) nanosleep(&(struct timespec){0, 1000000}, NULL);
}
void rte_delay_us_sleep(unsigned int us) { rte_delay_us_block(us); }
void rte_pause(void) { nanosleep(&(struct timespec){0, 20000}, NULL); }

/* ---- checksums ---- */
static uint16_t sum(const void *data, size_t len, uint32_t start)
{
    const uint8_t *p = data;
    uint64_t s = start;
    for (; len > 1; len -= 2, p += 2) s += (uint32_t)(p[0] | p[1] << 8);
    if (len) s += p[0];
    while (s >> 16) s = (s & 0xffff) + (s >> 16);
    return (uint16_t)s;
}
uint16_t rte_raw_cksum(const void *buf, size_t len) { return sum(buf, len, 0); }
uint16_t rte_ipv4_cksum(const struct rte_ipv4_hdr *ip)
{
    return (uint16_t)~sum(ip, (ip->version_ihl & 15) * 4, 0);
}
uint16_t rte_ipv4_phdr_cksum(const struct rte_ipv4_hdr *ip, uint64_t ol_flags)
{
    (void)ol_flags;
    struct { uint32_t src, dst; uint8_t zero, proto; uint16_t len; } ph = {ip->src_addr, ip->dst_addr, 0, ip->next_proto_id,
        rte_cpu_to_be_16(rte_be_to_cpu_16(ip->total_length) - (ip->version_ihl & 15) * 4)};
    return sum(&ph, sizeof ph, 0);
}
uint16_t rte_ipv4_udptcp_cksum(const struct rte_ipv4_hdr *ip, const void *l4)
{
    uint32_t len = rte_be_to_cpu_16(ip->total_length) - (ip->version_ihl & 15) * 4u;
    uint16_t s = (uint16_t)~sum(l4, len, rte_ipv4_phdr_cksum(ip, 0));
    return s ? s : 0xffff;
}

/* ---- packet buffers. Each has its own memory, so that the address sanitizer
 *      finds what is read or written behind its end. ---- */
struct rte_mempool { unsigned n, free; uint16_t room; struct rte_mbuf *all, **stack; pthread_mutex_t lock; };
struct rte_mempool *rte_pktmbuf_pool_create(const char *name, unsigned n, unsigned cache_size,
                                            uint16_t priv_size, uint16_t data_room_size, int socket_id)
{
    static double used_mb;
    double mb = n * (data_room_size + 256.0) / 1e6;
    (void)priv_size; (void)socket_id;
    if (cache_size > 512 || cache_size * 1.5 > n) wrong("pool: cache too large");
    if (used_mb + mb > setting("CARD_MEMORY_MB", 1e6)) { LOG("pool %s refused", name); errno = ENOMEM; return NULL; }
    used_mb += mb;
    LOG("pool %s n=%u room=%u", name, n, data_room_size);
    struct rte_mempool *p = calloc(1, sizeof *p);
    p->n = p->free = n; p->room = data_room_size;
    p->all = calloc(n, sizeof *p->all); p->stack = calloc(n, sizeof *p->stack);
    pthread_mutex_init(&p->lock, NULL);
    for (unsigned i = 0; i < n; i++) {
        p->stack[i] = &p->all[i]; p->all[i].pool = p; p->all[i].buf_len = data_room_size;
        p->all[i].buf_addr = malloc(data_room_size); memset(p->all[i].buf_addr, 0xaa, data_room_size);
    }
    return p;
}
int rte_pktmbuf_alloc_bulk(struct rte_mempool *p, struct rte_mbuf **m, unsigned count)
{
    int rc = -ENOENT;
    pthread_mutex_lock(&p->lock);
    if (p->free >= count) {
        for (unsigned i = 0; i < count; i++) {
            m[i] = p->stack[--p->free]; m[i]->in_use = 1;
            m[i]->ol_flags = 0; m[i]->pkt_len = 0; m[i]->data_len = 0; m[i]->data_off = RTE_PKTMBUF_HEADROOM;
            m[i]->l2_len = 0; m[i]->l3_len = 0; m[i]->l4_len = 0;
        }
        rc = 0;
    }
    pthread_mutex_unlock(&p->lock);
    return rc;
}
static void free_all(struct rte_mbuf **m, unsigned count)
{
    if (!count) return;
    struct rte_mempool *p = m[0]->pool;
    pthread_mutex_lock(&p->lock);
    for (unsigned i = 0; i < count; i++) {
        if (!m[i]->in_use) wrong("mbuf freed twice");
        m[i]->in_use = 0; p->stack[p->free++] = m[i];
    }
    pthread_mutex_unlock(&p->lock);
}
void rte_pktmbuf_free(struct rte_mbuf *m) { if (m) free_all(&m, 1); }
char *rte_pktmbuf_append(struct rte_mbuf *m, uint16_t len)
{
    if (len > m->buf_len - m->data_off - m->data_len) return NULL;
    char *p = (char *)m->buf_addr + m->data_off + m->data_len;
    m->data_len = (uint16_t)(m->data_len + len); m->pkt_len += len;
    return p;
}

/* ---- EAL ---- */
static unsigned lcores[RTE_MAX_LCORE], nb_lcores;
static pthread_t threads[RTE_MAX_LCORE];
static int running[RTE_MAX_LCORE];
struct job { lcore_function_t *f; void *arg; int id; };
static void *run_job(void *p)
{
    struct job j = *(struct job *)p;
    free(p);
    me = j.id;
    j.f(j.arg);
    pthread_mutex_lock(&clock_lock); falls_asleep(); pthread_mutex_unlock(&clock_lock);
    return NULL;
}

static int shares;      /* several packets in one buffer */
int rte_eal_init(int argc, char **argv)
{
    int i;
    if (getenv("CARD_LOG")) log_file = fopen(getenv("CARD_LOG"), "w");
    for (i = 1; i < argc && strcmp(argv[i], "--"); i++)
        if (!strcmp(argv[i], "-l") && i + 1 < argc)
            for (char *s = argv[++i]; s && *s; s = strchr(s, ',') ? strchr(s, ',') + 1 : NULL)
                lcores[nb_lcores++] = (unsigned)atoi(s);
        else if (!strcmp(argv[i], "-a") && i + 1 < argc) { shares = strstr(argv[++i], "mprq_en=1") != NULL; LOG("card %s", argv[i]); }
    if (!nb_lcores) nb_lcores = 1;
    fprintf(stderr, "EAL: Detected CPU lcores: 16\n");
    int memzone = open("memzone", O_CREAT | O_RDWR, 0600);      /* never closed, as in DPDK */
    if (memzone < 0 || flock(memzone, LOCK_EX | LOCK_NB)) {
        fprintf(stderr, "EAL: Cannot init memzone\n");
        return -1;
    }
    if (i >= argc) return argc - 1;
    argv[i] = argv[0];
    return i;
}
static int linux_mtu(int new_mtu);
static int vlan_mtu = -1;
int rte_eal_cleanup(void)
{
    if (linux_mtu(0) && vlan_mtu) LOG("vlan mtu=%d", vlan_mtu);
    LOG("cleanup linux_mtu=%d", linux_mtu(0));
    return 0;
}
void rte_exit(int exit_code, const char *format, ...)
{
    va_list a;
    fprintf(stderr, "EAL: Error - exiting with code: %d\n  Cause: ", exit_code);
    va_start(a, format); vfprintf(stderr, format, a); va_end(a);
    rte_eal_cleanup();
    exit(exit_code);
}
unsigned int rte_lcore_count(void) { return nb_lcores; }
unsigned int rte_socket_id(void) { return 0; }
unsigned int rte_get_next_lcore(unsigned int i, int skip_main, int wrap)
{
    unsigned k = 0;
    (void)wrap;
    if (i != (unsigned)-1) while (lcores[k++] != i) if (k == nb_lcores) return RTE_MAX_LCORE;
    if (k == 0 && skip_main) k = 1;
    return k < nb_lcores ? lcores[k] : RTE_MAX_LCORE;
}
int rte_eal_remote_launch(lcore_function_t *f, void *arg, unsigned int l)
{
    if (running[l]) return -EBUSY;
    struct job *j = malloc(sizeof *j);
    j->f = f; j->arg = arg; j->id = (int)l; running[l] = 1;
    pthread_mutex_lock(&clock_lock); awake++; pthread_mutex_unlock(&clock_lock);
    return pthread_create(&threads[l], NULL, run_job, j);
}
void rte_eal_mp_wait_lcore(void)
{
    pthread_mutex_lock(&clock_lock); falls_asleep(); pthread_mutex_unlock(&clock_lock);
    for (int l = 0; l < RTE_MAX_LCORE; l++) if (running[l]) { pthread_join(threads[l], NULL); running[l] = 0; }
    pthread_mutex_lock(&clock_lock); awake++; pthread_mutex_unlock(&clock_lock);
}

/* ---- the card ---- */
#define ALL_RSS (RTE_ETH_RSS_IP | RTE_ETH_RSS_TCP | RTE_ETH_RSS_UDP)
static const struct card { const char *name; int linux_too, whole_checksum, needs_queues, sets_mtu; uint16_t descs, max_mtu; uint64_t offloads, rss; } cards[] = {
    {"mlx5",  1, 1, 0, 1, 32768, 65535, 6, ALL_RSS},
    {"bnxt",  0, 0, 1, 1, 8192,  9574,  6, 0xd34},
    {"intel", 0, 0, 0, 1, 4096,  9702,  6, 0x38d34},
    {"plain", 0, 0, 0, 0, 1024,  9702,  0, 0},
};
static const struct card *card(void)
{
    const char *want = getenv("CARD") ? getenv("CARD") : "mlx5";
    for (unsigned i = 0; i < sizeof cards / sizeof *cards; i++) if (!strcmp(want, cards[i].name)) return &cards[i];
    wrong("no such CARD");
    return NULL;
}

static struct rte_eth_stats stats;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static int configured, is_started, isolated;
static unsigned nb_rules, for_linux;
static uint16_t nb_rxq, nb_txq, rx_descs[64], tx_descs[64];
static uint32_t mtu;
static struct rte_mempool *rx_pool;
static uint64_t tx_offloads, link_since, line_free;
static struct { uint64_t *leaves; unsigned first, used; } ring[64];     /* when each frame is out */
static FILE *tx_file;
static uint8_t **frames; static uint32_t *frame_len; static unsigned nb_frames; static uint64_t arrived;

/* Of the operating system, but not with the interfaces of this computer. */
static int linux_mtu(int new_mtu)
{
    static int now;
    static double lost_after = -1;
    if (!now) { now = (int)setting("CARD_LINUX_MTU", 1500); lost_after = setting("CARD_MTU_LOST", 0); vlan_mtu = (int)setting("CARD_VLAN_MTU", 0); }
    if (lost_after > 0 && started && rte_get_timer_cycles() > started + (uint64_t)(lost_after * 1e9)) {
        lost_after = 0; now = 1500;
        LOG("mtu lost");
    }
    const char *shared = getenv("CARD_MTU_FILE");
    FILE *f = shared ? fopen(shared, new_mtu ? "w" : "r") : NULL;
    if (f && !new_mtu && fscanf(f, "%d", &now) != 1) now = 0;
    if (f && new_mtu) fprintf(f, "%d", new_mtu);
    if (f) fclose(f);
    if (new_mtu) now = new_mtu;
    if (vlan_mtu > now) vlan_mtu = now;
    return now;
}
static int by_driver;
char *if_indextoname(unsigned int index, char *name) { return index == 7 ? strcpy(name, "ens1") : NULL; }
int ioctl(int fd, unsigned long request, ...)
{
    va_list a;
    va_start(a, request);
    struct ifreq *r = va_arg(a, struct ifreq *);
    va_end(a);
    int is_vlan = !strcmp(r->ifr_name, "vlan7"), sets = request == SIOCSIFMTU;
    if (fd < 0 || (request != SIOCGIFMTU && !sets) || (!is_vlan && strcmp(r->ifr_name, "ens1"))) wrong("ioctl");
    if (sets && by_driver) LOG("driver sets mtu %d", r->ifr_mtu);
    else if (sets) LOG("linux sets mtu %d of %s", r->ifr_mtu, r->ifr_name);
    if (!is_vlan) r->ifr_mtu = linux_mtu(sets ? r->ifr_mtu : 0);
    else if (sets && r->ifr_mtu > linux_mtu(0)) return -1;
    else if (sets) vlan_mtu = r->ifr_mtu;
    else r->ifr_mtu = (linux_mtu(0), vlan_mtu);
    return 0;
}

/* The driver of the card. Its calls come to the function of the program. */
int driver_ioctl(int fd, unsigned long request, ...);
static int driver_sets_mtu(int new_mtu)
{
    struct ifreq r;
    memset(&r, 0, sizeof r);
    strcpy(r.ifr_name, "ens1");
    by_driver = 1;
    int rc = driver_ioctl(0, SIOCGIFMTU, &r);
    if (rc == 0 && r.ifr_mtu != new_mtu) {
        if (setting("CARD_KEEPS_MTU", 0) || new_mtu > 9978) rc = -EINVAL;
        r.ifr_mtu = new_mtu;
        if (rc == 0) rc = driver_ioctl(0, SIOCSIFMTU, &r);
        r.ifr_mtu = 0;
        if (rc == 0) rc = driver_ioctl(0, SIOCGIFMTU, &r);
        if (rc == 0 && r.ifr_mtu != new_mtu) rc = -EAGAIN;      /* it looks */
    }
    by_driver = 0;
    return rc;
}

uint16_t rte_eth_dev_count_avail(void) { return 1; }
int rte_eth_dev_is_valid_port(uint16_t port_id) { return port_id == 0; }
int rte_eth_dev_socket_id(uint16_t port_id) { (void)port_id; return 0; }

int rte_eth_dev_info_get(uint16_t port_id, struct rte_eth_dev_info *i)
{
    const struct card *c = card();
    (void)port_id;
    memset(i, 0, sizeof *i);
    i->if_index = c->linux_too ? 7 : 0;
    i->min_mtu = 68; i->max_mtu = (uint16_t)setting("CARD_MAX_MTU", c->max_mtu);
    i->min_rx_bufsize = 1024; i->max_rx_pktlen = c->linux_too ? 65536 : i->max_mtu + 26u;
    i->max_rx_queues = i->max_tx_queues = (uint16_t)setting("CARD_QUEUES", 64);
    i->tx_offload_capa = c->offloads; i->flow_type_rss_offloads = c->rss;
    i->rx_desc_lim = i->tx_desc_lim = (struct rte_eth_desc_lim){c->descs, 64, 8};
    return 0;
}

int rte_eth_dev_configure(uint16_t port_id, uint16_t rxq, uint16_t txq, const struct rte_eth_conf *c)
{
    struct rte_eth_dev_info i;
    if (rte_eth_dev_info_get(port_id, &i)) return -EINVAL;
    LOG("configure rxq=%u txq=%u mq=%d rss=%llx mtu=%u", rxq, txq, c->rxmode.mq_mode,
        (unsigned long long)c->rx_adv_conf.rss_conf.rss_hf, c->rxmode.mtu);
    if (is_started) return -EBUSY;
    configured = 0;
    if (!rxq && !txq) rxq = txq = 1;
    if (rxq > i.max_rx_queues || txq > i.max_tx_queues) return -EINVAL;
    if (c->txmode.offloads & ~i.tx_offload_capa) return -EINVAL;
    if (c->rxmode.offloads & ~i.rx_offload_capa) return -EINVAL;
    if (c->rx_adv_conf.rss_conf.rss_hf & ~i.flow_type_rss_offloads) return -EINVAL;
    if (c->rxmode.mtu > i.max_mtu) return -EINVAL;
    memset(rx_descs, 0, sizeof rx_descs); memset(tx_descs, 0, sizeof tx_descs);
    nb_rxq = rxq; nb_txq = txq; tx_offloads = c->txmode.offloads;
    mtu = c->rxmode.mtu ? c->rxmode.mtu : RTE_ETHER_MTU;
    if (card()->linux_too && !setting("CARD_OLD_MLX5", 0) && driver_sets_mtu((int)mtu)) return -EINVAL;
    configured = 1;
    return 0;
}

static uint16_t adjust(uint32_t n, const struct rte_eth_desc_lim *l)
{
    n = (n + l->nb_align - 1) / l->nb_align * l->nb_align;
    return (uint16_t)RTE_MAX(RTE_MIN(n, (uint32_t)l->nb_max), (uint32_t)l->nb_min);
}
int rte_eth_dev_adjust_nb_rx_tx_desc(uint16_t port_id, uint16_t *rx, uint16_t *tx)
{
    struct rte_eth_dev_info i;
    if (rte_eth_dev_info_get(port_id, &i)) return -EINVAL;
    if (rx) *rx = adjust(*rx, &i.rx_desc_lim);
    if (tx) *tx = adjust(*tx, &i.tx_desc_lim);
    return 0;
}
static int bad_count(uint16_t n, const struct rte_eth_desc_lim *l)
{
    return n > l->nb_max || n < l->nb_min || n % l->nb_align;
}

int rte_eth_dev_set_mtu(uint16_t port_id, uint16_t new_mtu)
{
    struct rte_eth_dev_info i;
    if (!card()->sets_mtu) return -ENOTSUP;
    if (rte_eth_dev_info_get(port_id, &i) || new_mtu < i.min_mtu || new_mtu > i.max_mtu || !configured) return -EINVAL;
    if (is_started && !card()->linux_too) return -EBUSY;
    if (setting("CARD_KEEPS_MTU", 0) || (card()->linux_too && new_mtu > 9978)) return -EINVAL;
    LOG("set_mtu %u", new_mtu);
    mtu = new_mtu;
    return card()->linux_too ? driver_sets_mtu(new_mtu) : 0;
}

int rte_eth_rx_queue_setup(uint16_t port_id, uint16_t q, uint16_t n, unsigned int socket_id,
                           const struct rte_eth_rxconf *c, struct rte_mempool *pool)
{
    struct rte_eth_dev_info i;
    (void)socket_id; (void)c;
    if (rte_eth_dev_info_get(port_id, &i) || !configured || is_started || q >= nb_rxq) return -EINVAL;
    if (bad_count(n, &i.rx_desc_lim)) return -EINVAL;
    /* One frame in one buffer: nobody asked for scatter. */
    if (pool->room - RTE_PKTMBUF_HEADROOM < (int)mtu + 18) return -ENOSPC;
    rx_descs[q] = n; rx_pool = pool;
    if (q == 0) LOG("rx queue size=%u", n);
    return 0;
}
int rte_eth_tx_queue_setup(uint16_t port_id, uint16_t q, uint16_t n, unsigned int socket_id,
                           const struct rte_eth_txconf *c)
{
    struct rte_eth_dev_info i;
    (void)socket_id;
    if (rte_eth_dev_info_get(port_id, &i) || !configured || is_started || q >= nb_txq) return -EINVAL;
    if (bad_count(n, &i.tx_desc_lim) || (c && c->offloads & ~i.tx_offload_capa)) return -EINVAL;
    tx_descs[q] = n; free(ring[q].leaves); ring[q].leaves = calloc(n, sizeof *ring[q].leaves);
    return 0;
}

static void put32(uint32_t v) { fwrite(&v, 4, 1, tx_file); }
int rte_eth_dev_start(uint16_t port_id)
{
    (void)port_id;
    if (!configured || is_started) return -EINVAL;
    if (card()->needs_queues && (!nb_rxq || !nb_txq)) wrong("bnxt without a receive or a send queue");
    if (shares && setting("CARD_NO_SHARING", 0)) return -ENOMEM;
    if (setting("CARD_NEEDS_RXQ", 0) && !nb_rxq) { LOG("start refused"); return -EINVAL; }
    for (unsigned q = 0; q < nb_rxq; q++) {
        if (!rx_descs[q]) return -EINVAL;
        for (unsigned k = 0; k < rx_descs[q]; k++) {        /* the card takes a buffer for each */
            struct rte_mbuf *m;
            if (rte_pktmbuf_alloc_bulk(rx_pool, &m, 1)) return -ENOMEM;
        }
    }
    for (unsigned q = 0; q < nb_txq; q++) if (!tx_descs[q]) return -EINVAL;
    is_started = 1; started = rte_get_timer_cycles();
    clock_starts();
    link_since = started + (uint64_t)(setting("CARD_LINK_AFTER", 0) * 1e9);
    LOG("start");
    if (getenv("CARD_TX") && (tx_file = fopen(getenv("CARD_TX"), "wb"))) {
        put32(0xa1b23c4d); put32(0x00040002); put32(0); put32(0); put32(65535); put32(1);
    }
    FILE *f = getenv("CARD_RX") ? fopen(getenv("CARD_RX"), "rb") : NULL;
    uint32_t h[6];
    if (f && fread(h, 4, 6, f) == 6)
        while (fread(h, 4, 4, f) == 4) {
            frames = realloc(frames, (nb_frames + 1) * sizeof *frames);
            frame_len = realloc(frame_len, (nb_frames + 1) * sizeof *frame_len);
            frames[nb_frames] = malloc(h[2]);
            if (fread(frames[nb_frames], 1, h[2], f) != h[2]) break;
            frame_len[nb_frames++] = h[2];
        }
    if (f) fclose(f);
    return 0;
}
int rte_eth_dev_stop(uint16_t port_id)
{
    uint64_t now = rte_get_timer_cycles();
    unsigned lost = 0;
    (void)port_id;
    for (unsigned q = 0; q < nb_txq; q++)
        for (unsigned k = 0; k < ring[q].used; k++) lost += ring[q].leaves[(ring[q].first + k) % tx_descs[q]] > now;
    is_started = 0;
    LOG("ran %.2f s", (double)(now - started) / 1e9);
    LOG("stop lost_in_ring=%u", lost);
    if (nb_rules) LOG("for linux=%u", for_linux);
    if (tx_file) { fclose(tx_file); tx_file = NULL; }
    return 0;
}
int rte_eth_dev_close(uint16_t port_id) { (void)port_id; if (is_started) wrong("closed while it runs"); LOG("close"); return 0; }
int rte_eth_promiscuous_enable(uint16_t port_id) { (void)port_id; LOG("promiscuous"); return 0; }
int rte_flow_isolate(uint16_t port_id, int set, struct rte_flow_error *error)
{
    (void)port_id; (void)error;
    if (is_started) return -EBUSY;
    if (setting("CARD_NO_ISOLATE", 0)) return -ENOTSUP;
    isolated = set; LOG("isolate %d", set);
    return 0;
}
/* Rules for the packets that DPDK gets of an isolated port: the bytes of the
 * frame with the headers in their places. */
static struct rule { int vlan; uint8_t want[12 + 4], mask[12 + 4]; uint8_t proto, proto_mask; } rules[8];
struct rte_flow *rte_flow_create(uint16_t port_id, const struct rte_flow_attr *attr, const struct rte_flow_item *item,
                                 const struct rte_flow_action *action, struct rte_flow_error *error)
{
    (void)port_id;
    struct rule *r = &rules[nb_rules];
    if (!is_started || !isolated || !attr->ingress) wrong("a rule for a port that is not ours");
    error->message = "no such rule";
    if (setting("CARD_NO_RULES", 0) || attr->priority >= (uint32_t)setting("CARD_PRIORITIES", 4)) return NULL;
    memset(r, 0, sizeof *r); r->vlan = -1;
    if (item->type != RTE_FLOW_ITEM_TYPE_ETH || item->spec) wrong("a rule without Ethernet");
    if ((++item)->type == RTE_FLOW_ITEM_TYPE_VLAN)
        r->vlan = rte_be_to_cpu_16(((const struct rte_flow_item_vlan *)item++->spec)->hdr.vlan_tci);
    if (item->type != RTE_FLOW_ITEM_TYPE_IPV4) wrong("a rule without IPv4");
    const struct rte_ipv4_hdr *ip = item->spec, *ip_mask = item->mask;
    memcpy(r->want, &ip->src_addr, 8); memcpy(r->mask, &ip_mask->src_addr, 8);
    r->proto = ip->next_proto_id; r->proto_mask = ip_mask->next_proto_id;
    if ((++item)->type == RTE_FLOW_ITEM_TYPE_UDP || item->type == RTE_FLOW_ITEM_TYPE_TCP) {
        r->proto = item->type == RTE_FLOW_ITEM_TYPE_UDP ? 17 : 6; r->proto_mask = 0xFF;
        memcpy(r->want + 8, item->spec, 4); memcpy(r->mask + 8, item++->mask, 4);
    }
    if (item->type != RTE_FLOW_ITEM_TYPE_END) wrong("a rule that goes on");
    unsigned to = 1;
    if (action->type == RTE_FLOW_ACTION_TYPE_RSS) {
        const struct rte_flow_action_rss *rss = action->conf;
        to = rss->queue_num;
        if (!rss->types || to < 2) wrong("RSS for one queue");
        for (unsigned q = 0; q < to; q++) if (rss->queue[q] != q) wrong("a queue twice");
    }
    if (to != nb_rxq || action[1].type != RTE_FLOW_ACTION_TYPE_END) wrong("a queue that gets nothing");
    LOG("rule priority=%u vlan=%d proto=%d", attr->priority, r->vlan, r->proto_mask ? r->proto : -1);
    nb_rules++;
    return (struct rte_flow *)r;
}
static int is_ours(const uint8_t *b, uint32_t len)
{
    if (!isolated) return 1;
    const int tagged = b[12] == 0x81;
    const uint8_t *ip = b + (tagged ? 18 : 14);
    if (len < (uint32_t)(ip - b) + 28 || ip[-2] != 8 || ip[-1] != 0) return 0;
    for (unsigned i = 0; i < nb_rules; i++) {
        const struct rule *r = &rules[i];
        int fits = r->vlan < 0 || (tagged && ((b[14] & 15) << 8 | b[15]) == r->vlan);
        fits = fits && (ip[9] & r->proto_mask) == (r->proto & r->proto_mask);
        for (int k = 0; k < 12 && fits; k++)        /* addresses, then ports */
            fits = (ip[(k < 8 ? 12 : 20 - 8) + k] & r->mask[k]) == (r->want[k] & r->mask[k]);
        if (fits) return 1;
    }
    return 0;
}
int rte_eth_link_get_nowait(uint16_t port_id, struct rte_eth_link *link)
{
    (void)port_id;
    static int asked;
    if (++asked == 3) rte_delay_us_block((unsigned)(setting("CARD_LINK_SLOW", 0) * 1e6));
    memset(link, 0, sizeof *link);
    link->link_status = is_started && rte_get_timer_cycles() >= link_since;
    return 0;
}
int rte_eth_stats_get(uint16_t port_id, struct rte_eth_stats *s)
{
    (void)port_id;
    pthread_mutex_lock(&lock); *s = stats; pthread_mutex_unlock(&lock);
    return 0;
}

/* The longest frame, with a VLAN tag and without the checksum at its end. */
static uint32_t longest(void)
{
    static int linux_too = -1;
    if (linux_too < 0) linux_too = card()->linux_too;
    return (linux_too ? (uint32_t)linux_mtu(0) : mtu) + 18;
}

static void write_frame(const struct rte_mbuf *m, uint64_t when)
{
    static uint8_t b[65536];
    struct rte_ipv4_hdr *ip = (void *)(b + m->l2_len);
    struct rte_udp_hdr *udp = (void *)(b + m->l2_len + m->l3_len);
    memcpy(b, rte_pktmbuf_mtod(m, char *), m->pkt_len);
    if (m->ol_flags & RTE_MBUF_F_TX_IP_CKSUM) ip->hdr_checksum = (uint16_t)~sum(ip, m->l3_len, 0);
    if ((m->ol_flags & RTE_MBUF_F_TX_UDP_CKSUM) == RTE_MBUF_F_TX_UDP_CKSUM) {
        if (card()->whole_checksum) { udp->dgram_cksum = 0; udp->dgram_cksum = rte_ipv4_udptcp_cksum(ip, udp); }
        else {
            uint16_t s = (uint16_t)~sum(udp, m->pkt_len - m->l2_len - m->l3_len, 0);
            udp->dgram_cksum = s ? s : 0xffff;
        }
    }
    put32((uint32_t)((when - started) / 1000000000)); put32((uint32_t)((when - started) % 1000000000));
    put32(m->pkt_len); put32(m->pkt_len);
    fwrite(b, 1, m->pkt_len, tx_file);
}

uint16_t rte_eth_tx_burst(uint16_t port_id, uint16_t q, struct rte_mbuf **pkts, uint16_t n)
{
    static double gbps = -1;
    static unsigned group;
    uint16_t k = 0;
    (void)port_id;
    if (!is_started || q >= nb_txq) wrong("sent to a queue that is not there");
    pthread_mutex_lock(&lock);
    if (gbps < 0) { gbps = setting("CARD_GBPS", 0); group = (unsigned)setting("CARD_FREES", 1); }
    const uint32_t max_len = longest();
    uint64_t now = rte_get_timer_cycles();
    unsigned size = tx_descs[q], left = 0;
    const double full_after = setting("CARD_FULL_AFTER", 0);
    if (full_after > 0 && now > started + (uint64_t)(full_after * 1e9)) n = 0;
    while (left < ring[q].used && ring[q].leaves[(ring[q].first + left) % size] <= now) left++;
    left -= left % group;
    ring[q].first = (ring[q].first + left) % size; ring[q].used -= left;
    for (; k < n && ring[q].used < size; k++) {
        const struct rte_mbuf *m = pkts[k];
        if (!m || !m->in_use || m->data_len != m->pkt_len) wrong("sent a bad mbuf");
        if (m->ol_flags && (!(m->ol_flags & RTE_MBUF_F_TX_IPV4) || !tx_offloads)) wrong("checksum flags do not fit");
        if (m->pkt_len > max_len) { stats.oerrors++; continue; }      /* the card does not send it */
        if (gbps > 0 || now < link_since) {
            line_free = RTE_MAX(line_free, RTE_MAX(now, link_since));
            if (gbps > 0) line_free += (uint64_t)((m->pkt_len + 24) * 8 / gbps);   /* 4 more bytes, 20 between frames */
            ring[q].leaves[(ring[q].first + ring[q].used++) % size] = line_free;
        } else line_free = now;
        stats.opackets++;
        if (tx_file && line_free < started + 100000000000ULL) write_frame(m, line_free);
    }
    pthread_mutex_unlock(&lock);
    /* 1 us for a packet, and some time until a full card has room. */
    if (own_clock) sleep_until(now + (k ? 1000u * k : 10000));
    free_all(pkts, k);
    return k;
}

/* By addresses and ports; without RSS all frames come to queue 0. */
static unsigned queue_of(const uint8_t *b, uint32_t len)
{
    uint32_t h = 0, at = len > 18 && b[12] == 0x81 ? 30 : 26;
    if (nb_rxq < 2 || len < at + 12) return 0;
    for (int i = 0; i < 12; i++) h = h * 31 + b[at + i];
    return (h ^ h >> 13) % nb_rxq;
}
uint16_t rte_eth_rx_burst(uint16_t port_id, uint16_t q, struct rte_mbuf **pkts, uint16_t n)
{
    uint16_t k = 0;
    (void)port_id;
    if (!is_started || q >= nb_rxq) wrong("read from a queue that is not there");
    pthread_mutex_lock(&lock);
    uint64_t due = (uint64_t)((double)(rte_get_timer_cycles() - started) / 1e9 * setting("CARD_RX_PPS", 1000));
    while (rte_get_timer_cycles() < link_since && arrived < nb_frames && arrived < due) arrived++;
    while (arrived < nb_frames && arrived < due && k < n && queue_of(frames[arrived], frame_len[arrived]) == q) {
        const uint8_t *b = frames[arrived]; uint32_t len = frame_len[arrived++];
        if (!is_ours(b, len)) { for_linux++; continue; }
        if (len > longest() || len > mtu + 18) { stats.ierrors++; continue; }
        if (rte_pktmbuf_alloc_bulk(rx_pool, &pkts[k], 1)) { stats.rx_nombuf++; continue; }
        memcpy(rte_pktmbuf_append(pkts[k++], (uint16_t)len), b, len);
        stats.ipackets++;
    }
    pthread_mutex_unlock(&lock);
    return k;
}
