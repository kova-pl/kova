/* KOV-2179: Offline deterministic end-to-end tests for Kova's pure async DNS resolver.
 * Uses local loopback mock UDP + TCP servers with zero external internet dependency.
 */
#if defined(_WIN32)
#include <stdio.h>
int main(void) {
    puts("SKIP: KOV-2179 POSIX loopback async DNS suite skipped on Windows");
    return 0;
}
#else
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#elif defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#elif !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "kova/runtime/rt_net_public.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_sync.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <unistd.h>

#define ASSERT_TRUE(cond) do { \
    if (!(cond)) { \
        fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        exit(1); \
    } \
} while (0)

static int count_open_fds(void) {
    int count = 0;
    for (int fd = 0; fd < 512; ++fd) {
        if (fcntl(fd, F_GETFD) != -1) count++;
    }
    return count;
}

static uint16_t get_u16_be(const uint8_t* b) {
    return (uint16_t)(((uint16_t)b[0] << 8) | (uint16_t)b[1]);
}

static void put_u16_be(uint8_t* b, uint16_t v) {
    b[0] = (uint8_t)(v >> 8);
    b[1] = (uint8_t)(v & 0xff);
}

static void put_u32_be(uint8_t* b, uint32_t v) {
    b[0] = (uint8_t)((v >> 24) & 0xff);
    b[1] = (uint8_t)((v >> 16) & 0xff);
    b[2] = (uint8_t)((v >> 8) & 0xff);
    b[3] = (uint8_t)(v & 0xff);
}

static size_t encode_dns_name(uint8_t* out, const char* name) {
    size_t pos = 0;
    const char* p = name;
    while (*p) {
        const char* dot = strchr(p, '.');
        size_t len = dot ? (size_t)(dot - p) : strlen(p);
        out[pos++] = (uint8_t)len;
        memcpy(out + pos, p, len);
        pos += len;
        if (!dot) break;
        p = dot + 1;
    }
    out[pos++] = 0;
    return pos;
}

static size_t decode_qname(const uint8_t* pkt, size_t pkt_len, size_t pos, char* out, size_t out_cap) {
    size_t written = 0;
    while (pos < pkt_len) {
        uint8_t len = pkt[pos++];
        if (len == 0) {
            if (written < out_cap) out[written] = '\0';
            return pos;
        }
        if (pos + len > pkt_len) return 0;
        if (written > 0 && written < out_cap) out[written++] = '.';
        for (uint8_t i = 0; i < len && written + 1 < out_cap; ++i) {
            out[written++] = (char)pkt[pos + i];
        }
        pos += len;
    }
    return 0;
}

static size_t build_header(uint8_t* out, uint16_t id, uint16_t flags,
                           uint16_t qd, uint16_t an, uint16_t ns, uint16_t ar) {
    put_u16_be(out + 0, id);
    put_u16_be(out + 2, flags);
    put_u16_be(out + 4, qd);
    put_u16_be(out + 6, an);
    put_u16_be(out + 8, ns);
    put_u16_be(out + 10, ar);
    return 12;
}

static size_t append_question(uint8_t* out, size_t pos, const char* name, uint16_t qtype) {
    pos += encode_dns_name(out + pos, name);
    put_u16_be(out + pos, qtype); pos += 2;
    put_u16_be(out + pos, 1); pos += 2;
    return pos;
}

static size_t append_ptr(uint8_t* out, size_t pos, uint16_t offset) {
    put_u16_be(out + pos, (uint16_t)(0xC000 | offset));
    return pos + 2;
}

static size_t append_a_ptr(uint8_t* out, size_t pos, uint16_t name_off, uint8_t a, uint8_t b, uint8_t c, uint8_t d) {
    pos = append_ptr(out, pos, name_off);
    put_u16_be(out + pos, 1); pos += 2;    /* A */
    put_u16_be(out + pos, 1); pos += 2;    /* IN */
    put_u32_be(out + pos, 60); pos += 4;   /* TTL */
    put_u16_be(out + pos, 4); pos += 2;    /* RDLEN */
    out[pos++] = a; out[pos++] = b; out[pos++] = c; out[pos++] = d;
    return pos;
}

static size_t append_aaaa_ptr(uint8_t* out, size_t pos, uint16_t name_off, const char* ip6) {
    pos = append_ptr(out, pos, name_off);
    put_u16_be(out + pos, 28); pos += 2;   /* AAAA */
    put_u16_be(out + pos, 1); pos += 2;    /* IN */
    put_u32_be(out + pos, 60); pos += 4;
    put_u16_be(out + pos, 16); pos += 2;
    ASSERT_TRUE(inet_pton(AF_INET6, ip6, out + pos) == 1);
    return pos + 16;
}

static size_t append_cname_ptr(uint8_t* out, size_t pos, uint16_t name_off, const char* target) {
    pos = append_ptr(out, pos, name_off);
    put_u16_be(out + pos, 5); pos += 2;    /* CNAME */
    put_u16_be(out + pos, 1); pos += 2;
    put_u32_be(out + pos, 60); pos += 4;
    size_t rdlen_pos = pos; pos += 2;
    size_t start = pos;
    pos += encode_dns_name(out + pos, target);
    put_u16_be(out + rdlen_pos, (uint16_t)(pos - start));
    return pos;
}

static size_t append_srv_ptr(uint8_t* out, size_t pos, uint16_t name_off,
                             uint16_t prio, uint16_t weight, uint16_t port, const char* target) {
    pos = append_ptr(out, pos, name_off);
    put_u16_be(out + pos, 33); pos += 2;   /* SRV */
    put_u16_be(out + pos, 1); pos += 2;
    put_u32_be(out + pos, 60); pos += 4;
    size_t rdlen_pos = pos; pos += 2;
    size_t start = pos;
    put_u16_be(out + pos, prio); pos += 2;
    put_u16_be(out + pos, weight); pos += 2;
    put_u16_be(out + pos, port); pos += 2;
    pos += encode_dns_name(out + pos, target);
    put_u16_be(out + rdlen_pos, (uint16_t)(pos - start));
    return pos;
}

static size_t append_txt_ptr(uint8_t* out, size_t pos, uint16_t name_off, const char* text) {
    size_t tlen = strlen(text);
    pos = append_ptr(out, pos, name_off);
    put_u16_be(out + pos, 16); pos += 2;   /* TXT */
    put_u16_be(out + pos, 1); pos += 2;
    put_u32_be(out + pos, 60); pos += 4;
    put_u16_be(out + pos, (uint16_t)(tlen + 1)); pos += 2;
    out[pos++] = (uint8_t)tlen;
    memcpy(out + pos, text, tlen);
    return pos + tlen;
}

typedef struct {
    int udp_fd;
    int tcp_fd;
    int decoy_udp_fd;
    uint16_t port;
    bool always_servfail;
    _Atomic bool stop;
    _Atomic int udp_queries;
    _Atomic int tcp_queries;
    _Atomic int retry_seen;
    _Atomic int got_aaaa_after_v4_partial_cancel;
    _Atomic uint16_t txids[32];
    _Atomic int txid_count;
} mock_dns_t;

static void send_full(int fd, const uint8_t* data, size_t len) {
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = send(fd, data + sent, len - sent, 0);
        if (n <= 0) return;
        sent += (size_t)n;
    }
}

static bool recv_exact(int fd, uint8_t* out, size_t len) {
    size_t got = 0;
    while (got < len) {
        ssize_t n = recv(fd, out + got, len - got, 0);
        if (n <= 0) return false;
        got += (size_t)n;
    }
    return true;
}

static size_t build_answer_for_query(const char* qname, uint16_t txid, uint16_t qtype,
                                     bool via_tcp, uint8_t* resp) {
    if (strcmp(qname, "nx.test") == 0) {
        size_t p = build_header(resp, txid, 0x8183, 1, 0, 0, 0); /* NXDOMAIN */
        return append_question(resp, p, qname, qtype);
    }
    if (strcmp(qname, "dual.test") == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        if (qtype == 1) return append_a_ptr(resp, p, 12, 198, 51, 100, 7);
        if (qtype == 28) return append_aaaa_ptr(resp, p, 12, "2001:db8::7");
    }
    if (strcmp(qname, "tc.test") == 0 && !via_tcp) {
        size_t p = build_header(resp, txid, 0x8380, 1, 0, 0, 0); /* TC=1 */
        return append_question(resp, p, qname, qtype);
    }
    if (strcmp(qname, "tc.test") == 0 && via_tcp) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        if (qtype == 1) return append_a_ptr(resp, p, 12, 203, 0, 113, 99);
        if (qtype == 28) return append_aaaa_ptr(resp, p, 12, "2001:db8::99");
    }
    if (strcmp(qname, "alias.test") == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        return append_cname_ptr(resp, p, 12, "mid.test");
    }
    if (strcmp(qname, "multi-cname.test") == 0) {
        /* Regression: CNAME followed by another RR in the same answer section. */
        size_t p = build_header(resp, txid, 0x8180, 1, 2, 0, 0);
        p = append_question(resp, p, qname, qtype);
        p = append_cname_ptr(resp, p, 12, "leaf.test");
        return append_txt_ptr(resp, p, 12, "extra-after-cname");
    }
    if (strcmp(qname, "v4only-slow6.test") == 0 && qtype == 1) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        return append_a_ptr(resp, p, 12, 198, 51, 100, 44);
    }
    if (strcmp(qname, "v6only-slow4.test") == 0 && qtype == 28) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        return append_aaaa_ptr(resp, p, 12, "2001:db8::44");
    }
    if (strcmp(qname, "failover.test") == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, (qtype == 1) ? 1 : 0, 0, 0);
        p = append_question(resp, p, qname, qtype);
        if (qtype == 1) return append_a_ptr(resp, p, 12, 192, 0, 2, 200);
        return p;
    }
    if (strcmp(qname, "_http._tcp.failover.test") == 0 && qtype == 33) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        return append_srv_ptr(resp, p, 12, 10, 20, 8443, "ok.failover.test");
    }
    if (strcmp(qname, "mid.test") == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        return append_cname_ptr(resp, p, 12, "leaf.test");
    }
    if (strcmp(qname, "leaf.test") == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        if (qtype == 1) return append_a_ptr(resp, p, 12, 203, 0, 113, 42);
        if (qtype == 28) return append_aaaa_ptr(resp, p, 12, "2001:db8::42");
    }
    if (strcmp(qname, "loop-a.test") == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        return append_cname_ptr(resp, p, 12, "loop-b.test");
    }
    if (strcmp(qname, "loop-b.test") == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        return append_cname_ptr(resp, p, 12, "loop-a.test");
    }
    if (strcmp(qname, "retry.test") == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        if (qtype == 1) return append_a_ptr(resp, p, 12, 192, 0, 2, 55);
        return build_header(resp, txid, 0x8180, 1, 0, 0, 0);
    }
    if (strcmp(qname, "txid.test") == 0 || strcmp(qname, "spoof.test") == 0 ||
        strcmp(qname, "malformed.test") == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        if (qtype == 1) return append_a_ptr(resp, p, 12, 192, 0, 2, 88);
        return build_header(resp, txid, 0x8180, 1, 0, 0, 0);
    }
    if (strcmp(qname, "_http._tcp.svc.test") == 0 && qtype == 33) {
        size_t p = build_header(resp, txid, 0x8180, 1, 3, 0, 0);
        p = append_question(resp, p, qname, qtype);
        p = append_srv_ptr(resp, p, 12, 20, 5, 8080, "b.svc.test");
        p = append_srv_ptr(resp, p, 12, 10, 10, 80, "low.svc.test");
        p = append_srv_ptr(resp, p, 12, 10, 50, 443, "high.svc.test");
        return p;
    }
    if (strncmp(qname, "rng-", 4) == 0) {
        size_t p = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
        p = append_question(resp, p, qname, qtype);
        if (qtype == 1) return append_a_ptr(resp, p, 12, 192, 0, 2, 1);
        size_t ep = build_header(resp, txid, 0x8180, 1, 0, 0, 0);
        return append_question(resp, ep, qname, qtype);
    }
    size_t p = build_header(resp, txid, 0x8183, 1, 0, 0, 0);
    return append_question(resp, p, qname, qtype);
}

static void send_malformed_packets(int udp_fd, const struct sockaddr_in* cli, socklen_t clilen,
                                   uint16_t txid, const char* qname, uint16_t qtype) {
    uint8_t bad[256];
    /* 1. Self compression pointer (0xC0 0x0C) in question */
    size_t p = build_header(bad, txid, 0x8180, 1, 0, 0, 0);
    bad[p++] = 0xC0; bad[p++] = 0x0C;
    put_u16_be(bad + p, qtype); p += 2;
    put_u16_be(bad + p, 1); p += 2;
    sendto(udp_fd, bad, p, 0, (const struct sockaddr*)cli, clilen);

    /* 2. Forward compression pointer (points past end) */
    p = build_header(bad, txid, 0x8180, 1, 0, 0, 0);
    bad[p++] = 0xC0; bad[p++] = 0x40;
    put_u16_be(bad + p, qtype); p += 2;
    put_u16_be(bad + p, 1); p += 2;
    sendto(udp_fd, bad, p, 0, (const struct sockaddr*)cli, clilen);

    /* 3. Wrong QTYPE */
    p = build_header(bad, txid, 0x8180, 1, 0, 0, 0);
    p = append_question(bad, p, qname, 16 /* TXT */);
    sendto(udp_fd, bad, p, 0, (const struct sockaddr*)cli, clilen);

    /* 4. Wrong QNAME */
    p = build_header(bad, txid, 0x8180, 1, 0, 0, 0);
    p = append_question(bad, p, "evil.test", qtype);
    sendto(udp_fd, bad, p, 0, (const struct sockaddr*)cli, clilen);

    /* 5. Truncated A RDATA (3 bytes instead of 4) */
    p = build_header(bad, txid, 0x8180, 1, 1, 0, 0);
    p = append_question(bad, p, qname, qtype);
    p = append_ptr(bad, p, 12);
    put_u16_be(bad + p, 1); p += 2;
    put_u16_be(bad + p, 1); p += 2;
    put_u32_be(bad + p, 60); p += 4;
    put_u16_be(bad + p, 3); p += 2;
    bad[p++] = 1; bad[p++] = 2; bad[p++] = 3;
    sendto(udp_fd, bad, p, 0, (const struct sockaddr*)cli, clilen);

    /* 6. Trailing garbage byte after valid packet */
    p = build_header(bad, txid, 0x8180, 1, 1, 0, 0);
    p = append_question(bad, p, qname, qtype);
    p = append_a_ptr(bad, p, 12, 6, 6, 6, 6);
    bad[p++] = 0xAA;
    sendto(udp_fd, bad, p, 0, (const struct sockaddr*)cli, clilen);
}

static void* mock_server_thread(void* arg) {
    mock_dns_t* srv = (mock_dns_t*)arg;
    uint8_t buf[2048];
    uint8_t resp[2048];
    while (!atomic_load(&srv->stop)) {
        fd_set rfds;
        FD_ZERO(&rfds);
        FD_SET(srv->udp_fd, &rfds);
        FD_SET(srv->tcp_fd, &rfds);
        int maxfd = srv->udp_fd > srv->tcp_fd ? srv->udp_fd : srv->tcp_fd;
        struct timeval tv = {0, 20000};
        int ready = select(maxfd + 1, &rfds, NULL, NULL, &tv);
        if (ready <= 0) continue;

        if (FD_ISSET(srv->udp_fd, &rfds)) {
            struct sockaddr_in cli;
            socklen_t clilen = sizeof(cli);
            ssize_t n = recvfrom(srv->udp_fd, buf, sizeof(buf), 0, (struct sockaddr*)&cli, &clilen);
            if (n >= 17) {
                atomic_fetch_add(&srv->udp_queries, 1);
                uint16_t txid = get_u16_be(buf);
                char qname[256] = {0};
                size_t after = decode_qname(buf, (size_t)n, 12, qname, sizeof(qname));
                if (after > 0 && after + 4 <= (size_t)n) {
                    uint16_t qtype = get_u16_be(buf + after);
                    if (strncmp(qname, "rng-", 4) == 0 && qtype == 1) {
                        int idx = atomic_fetch_add(&srv->txid_count, 1);
                        if (idx < 32) atomic_store(&srv->txids[idx], txid);
                    }
                    if (srv->always_servfail) {
                        size_t sflen = build_header(resp, txid, 0x8182, 1, 0, 0, 0); /* SERVFAIL */
                        sflen = append_question(resp, sflen, qname, qtype);
                        sendto(srv->udp_fd, resp, sflen, 0, (const struct sockaddr*)&cli, clilen);
                        continue;
                    }
                    if (strcmp(qname, "blackhole.test") == 0 ||
                        (strcmp(qname, "v4only-slow6.test") == 0 && qtype == 28) ||
                        (strcmp(qname, "v6only-slow4.test") == 0 && qtype == 1)) {
                        if (strcmp(qname, "v4only-slow6.test") == 0 && qtype == 28) {
                            atomic_fetch_add(&srv->got_aaaa_after_v4_partial_cancel, 1);
                        }
                        continue; /* Drop silently */
                    }
                    if (strcmp(qname, "retry.test") == 0 && qtype == 1) {
                        if (atomic_fetch_add(&srv->retry_seen, 1) == 0) {
                            continue; /* Drop first attempt to force retry */
                        }
                    }
                    if (strcmp(qname, "txid.test") == 0 && qtype == 1) {
                        size_t badlen = build_header(resp, (uint16_t)(txid ^ 1), 0x8180, 1, 1, 0, 0);
                        badlen = append_question(resp, badlen, qname, qtype);
                        badlen = append_a_ptr(resp, badlen, 12, 6, 6, 6, 6);
                        sendto(srv->udp_fd, resp, badlen, 0, (const struct sockaddr*)&cli, clilen);
                    }
                    if (strcmp(qname, "spoof.test") == 0 && qtype == 1) {
                        size_t spflen = build_header(resp, txid, 0x8180, 1, 1, 0, 0);
                        spflen = append_question(resp, spflen, qname, qtype);
                        spflen = append_a_ptr(resp, spflen, 12, 6, 6, 6, 6);
                        sendto(srv->decoy_udp_fd, resp, spflen, 0, (const struct sockaddr*)&cli, clilen);
                    }
                    if (strcmp(qname, "malformed.test") == 0 && qtype == 1) {
                        send_malformed_packets(srv->udp_fd, &cli, clilen, txid, qname, qtype);
                    }
                    size_t rlen = build_answer_for_query(qname, txid, qtype, false, resp);
                    if (rlen >= 12) {
                        if (qtype == 28 && get_u16_be(resp + 6) == 0 && strcmp(qname, "tc.test") != 0 &&
                            strcmp(qname, "nx.test") != 0 && strcmp(qname, "dual.test") != 0 &&
                            strcmp(qname, "leaf.test") != 0 && strcmp(qname, "failover.test") != 0) {
                            rlen = append_question(resp, 12, qname, qtype);
                        }
                        sendto(srv->udp_fd, resp, rlen, 0, (const struct sockaddr*)&cli, clilen);
                    }
                }
            }
        }

        if (FD_ISSET(srv->tcp_fd, &rfds)) {
            int cfd = accept(srv->tcp_fd, NULL, NULL);
            if (cfd >= 0) {
                uint8_t plen[2];
                if (recv_exact(cfd, plen, 2)) {
                    uint16_t qlen = get_u16_be(plen);
                    if (qlen >= 17 && qlen <= sizeof(buf) && recv_exact(cfd, buf, qlen)) {
                        atomic_fetch_add(&srv->tcp_queries, 1);
                        uint16_t txid = get_u16_be(buf);
                        char qname[256] = {0};
                        size_t after = decode_qname(buf, qlen, 12, qname, sizeof(qname));
                        if (after > 0 && after + 4 <= qlen) {
                            uint16_t qtype = get_u16_be(buf + after);
                            size_t rlen = build_answer_for_query(qname, txid, qtype, true, resp + 2);
                            if (rlen >= 12) {
                                put_u16_be(resp, (uint16_t)rlen);
                                send_full(cfd, resp, rlen + 2);
                            }
                        }
                    }
                }
                close(cfd);
            }
        }
    }
    return NULL;
}

static void start_mock_server(mock_dns_t* srv) {
    memset(srv, 0, sizeof(*srv));
    srv->udp_fd = socket(AF_INET, SOCK_DGRAM, 0);
    srv->tcp_fd = socket(AF_INET, SOCK_STREAM, 0);
    srv->decoy_udp_fd = socket(AF_INET, SOCK_DGRAM, 0);
    ASSERT_TRUE(srv->udp_fd >= 0 && srv->tcp_fd >= 0 && srv->decoy_udp_fd >= 0);

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    ASSERT_TRUE(bind(srv->udp_fd, (const struct sockaddr*)&addr, sizeof(addr)) == 0);
    socklen_t alen = sizeof(addr);
    ASSERT_TRUE(getsockname(srv->udp_fd, (struct sockaddr*)&addr, &alen) == 0);
    srv->port = ntohs(addr.sin_port);

    int one = 1;
    setsockopt(srv->tcp_fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    ASSERT_TRUE(bind(srv->tcp_fd, (const struct sockaddr*)&addr, sizeof(addr)) == 0);
    ASSERT_TRUE(listen(srv->tcp_fd, 16) == 0);

    struct sockaddr_in daddr;
    memset(&daddr, 0, sizeof(daddr));
    daddr.sin_family = AF_INET;
    daddr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    daddr.sin_port = 0;
    ASSERT_TRUE(bind(srv->decoy_udp_fd, (const struct sockaddr*)&daddr, sizeof(daddr)) == 0);
}

static void stop_mock_server(mock_dns_t* srv, pthread_t th) {
    atomic_store(&srv->stop, true);
    pthread_join(th, NULL);
    close(srv->udp_fd);
    close(srv->tcp_fd);
    close(srv->decoy_udp_fd);
}

typedef struct {
    keel_cancel_source_t* src;
    uint32_t delay_ms;
} cancel_arg_t;

static void* cancel_after_thread(void* arg) {
    cancel_arg_t* c = (cancel_arg_t*)arg;
    struct timespec ts = {0, (long)c->delay_ms * 1000000L};
    nanosleep(&ts, NULL);
    keel_cancel_source_cancel(c->src);
    return NULL;
}

typedef struct {
    keel_cancel_source_t* src;
    _Atomic int* aaaa_count;
    _Atomic bool* query_done;
    uint64_t timeout_ns;
} cancel_on_aaaa_arg_t;

static void* cancel_after_aaaa_thread(void* arg) {
    cancel_on_aaaa_arg_t* c = (cancel_on_aaaa_arg_t*)arg;
    uint64_t deadline = keel_monotonic_now_ns() + c->timeout_ns;
    struct timespec poll = {0, 1000000L};
    while (atomic_load(c->aaaa_count) == 0 &&
           !atomic_load(c->query_done) &&
           keel_monotonic_now_ns() < deadline) {
        nanosleep(&poll, NULL);
    }
    if (atomic_load(c->aaaa_count) > 0 && !atomic_load(c->query_done)) {
        keel_cancel_source_cancel(c->src);
    }
    return NULL;
}

typedef struct {
    keel_cancel_state_t* token;
    const char* host;
    uint16_t port;
    _Atomic bool done;
    _Atomic bool was_empty;
    _Atomic uint64_t elapsed_ns;
} cancel_query_arg_t;

static void* run_canceled_query(void* arg) {
    cancel_query_arg_t* q = (cancel_query_arg_t*)arg;
    keel_context_frame_t* frame = keel_current_frame();
    keel_cancel_state_t* prev = frame->cancel_state;
    frame->cancel_state = q->token;
    uint64_t t0 = keel_monotonic_now_ns();
    const char* res = kova_dns_resolve_with_server(q->host, "127.0.0.1", q->port, 10000, 1);
    uint64_t t1 = keel_monotonic_now_ns();
    frame->cancel_state = prev;
    atomic_store(&q->was_empty, res && res[0] == '\0');
    atomic_store(&q->elapsed_ns, t1 - t0);
    atomic_store(&q->done, true);
    return NULL;
}

int main(void) {
    /* Force reactor initialization before measuring fd baseline. */
    const char* warm = keel_net_resolve_host("127.0.0.1", 443);
    ASSERT_TRUE(warm && strcmp(warm, "127.0.0.1") == 0);
    int fd_baseline = count_open_fds();

    /* 1. KOVA_DNS_MODE checks & numeric/localhost fast-paths. */
    ASSERT_TRUE(setenv("KOVA_DNS_MODE", "system", 1) == 0);
    ASSERT_TRUE(kova_dns_mode() == 2);
    const char* sys_local = keel_net_resolve_host("localhost", 443);
    ASSERT_TRUE(sys_local && (strstr(sys_local, "127.0.0.1") || strstr(sys_local, "::1")));

    ASSERT_TRUE(setenv("KOVA_DNS_MODE", "kova", 1) == 0);
    ASSERT_TRUE(kova_dns_mode() == 1);
    const char* kova_local = keel_net_resolve_host("localhost", 443);
    ASSERT_TRUE(kova_local && strstr(kova_local, "127.0.0.1") && strstr(kova_local, "::1"));
    const char* kova_bracket = keel_net_resolve_host("[::1]", 443);
    ASSERT_TRUE(kova_bracket && strcmp(kova_bracket, "::1") == 0);

    ASSERT_TRUE(setenv("KOVA_DNS_MODE", "auto", 1) == 0);
    ASSERT_TRUE(kova_dns_mode() == 0);

    /* 2. Start loopback mock UDP+TCP DNS server. */
    mock_dns_t srv;
    start_mock_server(&srv);
    pthread_t th;
    ASSERT_TRUE(pthread_create(&th, NULL, mock_server_thread, &srv) == 0);
    fd_baseline = count_open_fds();

    /* 3. A + AAAA resolution */
    const char* dual = kova_dns_resolve_with_server("dual.test", "127.0.0.1", srv.port, 500, 2);
    ASSERT_TRUE(dual && strstr(dual, "198.51.100.7") && strstr(dual, "2001:db8::7"));

    /* 4. NXDOMAIN */
    const char* nx = kova_dns_resolve_with_server("nx.test", "127.0.0.1", srv.port, 500, 1);
    ASSERT_TRUE(nx && nx[0] == '\0');

    /* 5. CNAME chaining (alias -> mid -> leaf -> A + AAAA) */
    const char* alias = kova_dns_resolve_with_server("alias.test", "127.0.0.1", srv.port, 500, 2);
    ASSERT_TRUE(alias && strstr(alias, "203.0.113.42") && strstr(alias, "2001:db8::42"));

    /* 6. CNAME loop termination */
    const char* loop = kova_dns_resolve_with_server("loop-a.test", "127.0.0.1", srv.port, 500, 1);
    ASSERT_TRUE(loop && loop[0] == '\0');

    /* 7. UDP retry on timeout */
    const char* retry = kova_dns_resolve_with_server("retry.test", "127.0.0.1", srv.port, 120, 2);
    ASSERT_TRUE(retry && strstr(retry, "192.0.2.55"));
    ASSERT_TRUE(atomic_load(&srv.retry_seen) >= 2);

    /* 8. TXID mismatch rejection */
    const char* txid = kova_dns_resolve_with_server("txid.test", "127.0.0.1", srv.port, 500, 1);
    ASSERT_TRUE(txid && strcmp(txid, "192.0.2.88") == 0);

    /* 9. Source-port mismatch rejection */
    const char* spoof = kova_dns_resolve_with_server("spoof.test", "127.0.0.1", srv.port, 500, 1);
    ASSERT_TRUE(spoof && strcmp(spoof, "192.0.2.88") == 0);

    /* 10. Malformed / cyclic / forward-pointer / truncated / trailing-garbage resilience */
    const char* mal = kova_dns_resolve_with_server("malformed.test", "127.0.0.1", srv.port, 500, 1);
    ASSERT_TRUE(mal && strcmp(mal, "192.0.2.88") == 0);

    /* 11. Live TC=1 UDP -> TCP fallback (RFC 1035 §4.2.2) */
    int tcp_before = atomic_load(&srv.tcp_queries);
    const char* tc = kova_dns_resolve_with_server("tc.test", "127.0.0.1", srv.port, 500, 1);
    ASSERT_TRUE(tc && strstr(tc, "203.0.113.99") && strstr(tc, "2001:db8::99"));
    ASSERT_TRUE(atomic_load(&srv.tcp_queries) == tcp_before + 2);

    /* 12. SRV lookup with RFC 2782 priority ASC / weight DESC sorting */
    const char* srvs = kova_dns_resolve_srv_with_server("_http._tcp.svc.test", "127.0.0.1", srv.port, 500, 1);
    ASSERT_TRUE(srvs && strcmp(srvs,
        "10 50 443 high.svc.test\n"
        "10 10 80 low.svc.test\n"
        "20 5 8080 b.svc.test") == 0);

    /* 13. CSPRNG transaction ID randomness check (16 queries must not be sequential) */
    for (int i = 0; i < 16; ++i) {
        char host[32];
        snprintf(host, sizeof(host), "rng-%d.test", i);
        const char* r = kova_dns_resolve_with_server(host, "127.0.0.1", srv.port, 500, 1);
        ASSERT_TRUE(r && strstr(r, "192.0.2.1"));
    }
    int tx_n = atomic_load(&srv.txid_count);
    ASSERT_TRUE(tx_n == 16);
    int sequential_pairs = 0;
    int distinct = 0;
    for (int i = 0; i < tx_n; ++i) {
        uint16_t a = atomic_load(&srv.txids[i]);
        bool unique = true;
        for (int j = 0; j < i; ++j) {
            if (atomic_load(&srv.txids[j]) == a) unique = false;
        }
        if (unique) distinct++;
        if (i > 0) {
            uint16_t prev = atomic_load(&srv.txids[i - 1]);
            if (a == (uint16_t)(prev + 1)) sequential_pairs++;
        }
    }
    ASSERT_TRUE(distinct >= 14);
    ASSERT_TRUE(sequential_pairs < 3);

    /* 14. Deadline timeout on unresponsive blackhole UDP socket */
    uint64_t t0 = keel_monotonic_now_ns();
    const char* bh = kova_dns_resolve_with_server("blackhole.test", "127.0.0.1", srv.port, 100, 1);
    uint64_t elapsed_ms = (keel_monotonic_now_ns() - t0) / 1000000ULL;
    ASSERT_TRUE(bh && bh[0] == '\0');
    ASSERT_TRUE(elapsed_ms >= 80 && elapsed_ms < 1000);

    /* 15. Structured cancellation aborts in-flight blackhole UDP query promptly */
    keel_cancel_source_t csrc;
    keel_cancel_source_init(&csrc);
    cancel_query_arg_t qarg = {keel_cancel_source_token(&csrc), "blackhole.test", srv.port, false, false, 0};
    cancel_arg_t carg = {&csrc, 60};
    pthread_t qth, cth;
    ASSERT_TRUE(pthread_create(&qth, NULL, run_canceled_query, &qarg) == 0);
    ASSERT_TRUE(pthread_create(&cth, NULL, cancel_after_thread, &carg) == 0);
    pthread_join(cth, NULL);
    pthread_join(qth, NULL);
    ASSERT_TRUE(atomic_load(&qarg.done) && atomic_load(&qarg.was_empty));
    ASSERT_TRUE(atomic_load(&qarg.elapsed_ns) < UINT64_C(1000000000));

    /* 16. Runtime resolv.conf options parsing regression (ndots/timeout/attempts) */
    int32_t opt_ndots = -1, opt_timeout_ms = -1, opt_attempts = -1;
    ASSERT_TRUE(kova_dns_parse_resolv_options_for_test(
        "nameserver 127.0.0.1\noptions ndots:3 timeout:2 attempts:4\n",
        &opt_ndots, &opt_timeout_ms, &opt_attempts));
    ASSERT_TRUE(opt_ndots == 3 && opt_timeout_ms == 2000 && opt_attempts == 4);

    /* 17. Runtime strict NSS eligibility regression */
    ASSERT_TRUE(kova_dns_nsswitch_allows_async_for_test("hosts: files dns\n"));
    ASSERT_TRUE(!kova_dns_nsswitch_allows_async_for_test("hosts: dns files\n"));
    ASSERT_TRUE(!kova_dns_nsswitch_allows_async_for_test("hosts: files [NOTFOUND=return] dns\n"));
    ASSERT_TRUE(!kova_dns_nsswitch_allows_async_for_test("hosts: files myhostname dns\n"));
    ASSERT_TRUE(!kova_dns_nsswitch_allows_async_for_test("hosts: files resolve dns\n"));
    ASSERT_TRUE(!kova_dns_nsswitch_allows_async_for_test("hosts: files mdns4_minimal [NOTFOUND=return] dns\n"));
    ASSERT_TRUE(!kova_dns_nsswitch_allows_async_for_test("hosts: files\n"));
    ASSERT_TRUE(kova_dns_nsswitch_allows_async_for_test("passwd: files ldap\n"));

    /* 18. Multi-RR CNAME+TXT regression (owner decode must not clobber cname_buf) */
    const char* mc = kova_dns_resolve_with_server("multi-cname.test", "127.0.0.1", srv.port, 500, 1);
    ASSERT_TRUE(mc && strstr(mc, "203.0.113.42") && strstr(mc, "2001:db8::42"));

    /* 19. One address family timing out must preserve usable result from the other family */
    const char* v4_ok = kova_dns_resolve_with_server("v4only-slow6.test", "127.0.0.1", srv.port, 120, 1);
    ASSERT_TRUE(v4_ok && strcmp(v4_ok, "198.51.100.44") == 0);
    const char* v6_ok = kova_dns_resolve_with_server("v6only-slow4.test", "127.0.0.1", srv.port, 120, 1);
    ASSERT_TRUE(v6_ok && strcmp(v6_ok, "2001:db8::44") == 0);

    /* 20. Two-nameserver SERVFAIL failover (both A and SRV) */
    mock_dns_t sf_srv;
    start_mock_server(&sf_srv);
    sf_srv.always_servfail = true;
    pthread_t sf_th;
    ASSERT_TRUE(pthread_create(&sf_th, NULL, mock_server_thread, &sf_srv) == 0);
    char srv_list[64];
    snprintf(srv_list, sizeof(srv_list), "127.0.0.1:%u,127.0.0.1:%u", sf_srv.port, srv.port);
    const char* fo_a = kova_dns_resolve_with_servers("failover.test", srv_list, 500, 1);
    ASSERT_TRUE(fo_a && strcmp(fo_a, "192.0.2.200") == 0);
    const char* fo_srv = kova_dns_resolve_srv_with_servers("_http._tcp.failover.test", srv_list, 500, 1);
    ASSERT_TRUE(fo_srv && strcmp(fo_srv, "10 20 8443 ok.failover.test") == 0);
    ASSERT_TRUE(atomic_load(&sf_srv.udp_queries) >= 2);
    stop_mock_server(&sf_srv, sf_th);

    /* 21. Partial A result followed by cancellation mid-AAAA must propagate cancellation */
    atomic_store(&srv.got_aaaa_after_v4_partial_cancel, 0);
    keel_cancel_source_t psrc;
    keel_cancel_source_init(&psrc);
    cancel_query_arg_t pqarg = {keel_cancel_source_token(&psrc), "v4only-slow6.test", srv.port, false, false, 0};
    cancel_on_aaaa_arg_t pcarg = {&psrc, &srv.got_aaaa_after_v4_partial_cancel, &pqarg.done, UINT64_C(2000000000)};
    pthread_t pqth, pcth;
    ASSERT_TRUE(pthread_create(&pqth, NULL, run_canceled_query, &pqarg) == 0);
    ASSERT_TRUE(pthread_create(&pcth, NULL, cancel_after_aaaa_thread, &pcarg) == 0);
    pthread_join(pcth, NULL);
    pthread_join(pqth, NULL);
    ASSERT_TRUE(atomic_load(&srv.got_aaaa_after_v4_partial_cancel) == 1);
    ASSERT_TRUE(atomic_load(&pqarg.done) && atomic_load(&pqarg.was_empty));
    ASSERT_TRUE(atomic_load(&pqarg.elapsed_ns) < UINT64_C(1000000000));

    /* 22. Zero leaked file descriptors */
    int fd_after = count_open_fds();
    ASSERT_TRUE(fd_after == fd_baseline);

    stop_mock_server(&srv, th);
    puts("PASS: KOV-2179 async DNS end-to-end suite (UDP/TCP fallback, CNAME, multi-RR, family timeout, partial-A cancel, SERVFAIL failover, SRV, CSPRNG TXID, anti-spoof, options/NSS, deadline, cancel, 0 fd leak)");
    return 0;
}
#endif
