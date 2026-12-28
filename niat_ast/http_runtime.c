/* Runtime HTTP Niat: satu thread, poll() / WSAPoll(), keep-alive. */
#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0600   /* Vista+ untuk WSAPoll() dan GetTickCount64() */
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <sys/stat.h>
#include <stdint.h>
#include <string.h>
#include <time.h>

typedef SOCKET niat_sock_t;
typedef WSAPOLLFD niat_pollfd_t;
#define NIAT_INVALID_SOCK INVALID_SOCKET
#define NIAT_POLL_IN      POLLRDNORM
#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0
#endif
#ifndef MSG_MORE
#define MSG_MORE 0
#endif
#ifndef S_ISDIR
#define S_ISDIR(m) (((m) & S_IFMT) == S_IFDIR)
#endif
#define niat_strncasecmp   _strnicmp
#define niat_sock_close(s) closesocket(s)
#define niat_sock_errno()  WSAGetLastError()
#define NIAT_E_INTR        WSAEINTR
#define NIAT_E_ABORTED     WSAECONNABORTED
#define NIAT_E_MFILE       WSAEMFILE
#define NIAT_E_NFILE       WSAENOBUFS
#define NIAT_E_AGAIN       WSAEWOULDBLOCK
#define NIAT_E_WOULDBLOCK  WSAEWOULDBLOCK
#else
#include <sys/types.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <arpa/inet.h>
#include <unistd.h>
#include <fcntl.h>
#include <poll.h>
#include <errno.h>
#include <signal.h>
#include <strings.h>
#include <time.h>

typedef int niat_sock_t;
typedef struct pollfd niat_pollfd_t;
#define NIAT_INVALID_SOCK  (-1)
#define NIAT_POLL_IN       POLLIN
#define niat_strncasecmp   strncasecmp
#define niat_sock_close(s) close(s)
#define niat_sock_errno()  errno
#define NIAT_E_INTR        EINTR
#define NIAT_E_ABORTED     ECONNABORTED
#define NIAT_E_MFILE       EMFILE
#define NIAT_E_NFILE       ENFILE
#define NIAT_E_AGAIN       EAGAIN
#define NIAT_E_WOULDBLOCK  EWOULDBLOCK
#endif

#define NIAT_MAXFD    4096   /* Linux: fd tertinggi; Windows: kapasitas slot koneksi */
#define NIAT_REQMAX   8192   /* ukuran maksimum satu request (header + body) */
#define NIAT_IDLE_SEC 10     /* koneksi diam ditutup setelah ini */
#define NIAT_SEND_SEC 5      /* batas kirim untuk klien lambat */

typedef struct {
#ifdef _WIN32
    SOCKET sock;        /* handle SOCKET 64-bit asli (LLP64: tidak muat di long 32-bit) */
#endif
    char *buf;          /* NULL = slot kosong */
    size_t len;         /* byte di buffer */
    size_t req_len;     /* panjang request lengkap pertama, 0 = belum lengkap */
    time_t last;
    int keep, head, eof;
} NiatConn;

static NiatConn niat_conn[NIAT_MAXFD];
static int niat_maxfd = -1;
static int niat_cursor = 0;
static int niat_current = -1;   /* request yang sedang ditangani program */

#ifdef _WIN32
#define NIAT_MAX_LISTENERS 64
static SOCKET niat_listeners[NIAT_MAX_LISTENERS];
static int niat_listener_count = 0;
static int niat_free_slots[NIAT_MAXFD];
static int niat_free_top = 0;
static int niat_wsa_ready = 0;

static void niat_drop(int slot);

static void niat_wsa_cleanup(void) {
    if (!niat_wsa_ready) return;
    for (int i = 0; i < niat_listener_count; i++) {
        if (niat_listeners[i] != INVALID_SOCKET) {
            closesocket(niat_listeners[i]);
            niat_listeners[i] = INVALID_SOCKET;
        }
    }
    niat_listener_count = 0;
    for (int slot = 0; slot < NIAT_MAXFD; slot++) {
        if (niat_conn[slot].buf) {
            niat_drop(slot);
        }
    }
    WSACleanup();
    niat_wsa_ready = 0;
}

static int niat_wsa_init(void) {
    if (niat_wsa_ready) return 0;
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) return -1;
    niat_wsa_ready = 1;
    atexit(niat_wsa_cleanup);
    return 0;
}

static void niat_sock_perror(const char *msg) {
    fprintf(stderr, "%s: WSA error %d\n", msg, WSAGetLastError());
}

static void niat_set_nonblock(SOCKET s) {
    u_long mode = 1;
    ioctlsocket(s, FIONBIO, &mode);
}

static void niat_set_sndtimeo(SOCKET s, int sec) {
    DWORD ms = (DWORD)(sec * 1000);
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char *)&ms, (int)sizeof(ms));
}

static int niat_slot_alloc(void) {
    if (niat_free_top > 0) return niat_free_slots[--niat_free_top];
    if (niat_maxfd + 1 < NIAT_MAXFD) return ++niat_maxfd;
    return -1;
}

static void niat_slot_release(int slot) {
    if (niat_free_top < NIAT_MAXFD) niat_free_slots[niat_free_top++] = slot;
}

static SOCKET niat_slot_sock(int slot) { return niat_conn[slot].sock; }

static int niat_recv_nb(SOCKET s, char *dst, size_t cap) {
    return recv(s, dst, (int)cap, 0);
}

static int niat_send_chunk(SOCKET s, const char *src, size_t len, int flags) {
    int chunk = len > 1048576u ? 1048576 : (int)len;
    return send(s, src, chunk, flags);
}

static int niat_poll(niat_pollfd_t *pf, int n, int timeout_ms) {
    return WSAPoll(pf, (ULONG)n, timeout_ms);
}
#else
static void niat_sock_perror(const char *msg) { perror(msg); }

static void niat_set_nonblock(int s) {
    fcntl(s, F_SETFL, fcntl(s, F_GETFL, 0) | O_NONBLOCK);
}

static void niat_set_sndtimeo(int s, int sec) {
    struct timeval tv = { sec, 0 };
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
}

static int niat_slot_sock(int slot) { return slot; }

static ssize_t niat_recv_nb(int s, char *dst, size_t cap) {
    return recv(s, dst, cap, MSG_DONTWAIT);
}

static ssize_t niat_send_chunk(int s, const char *src, size_t len, int flags) {
    return send(s, src, len, flags | MSG_NOSIGNAL);
}

static int niat_poll(niat_pollfd_t *pf, int n, int timeout_ms) {
    return poll(pf, (nfds_t)n, timeout_ms);
}
#endif

static time_t niat_now(void) {
#ifdef _WIN32
    return (time_t)(GetTickCount64() / 1000ULL);
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec;
#endif
}

static void niat_drop(int slot) {
    if (slot < 0 || slot >= NIAT_MAXFD || !niat_conn[slot].buf) return;
    niat_sock_t s = niat_slot_sock(slot);
    free(niat_conn[slot].buf);
    memset(&niat_conn[slot], 0, sizeof(NiatConn));
    niat_sock_close(s);
#ifdef _WIN32
    niat_slot_release(slot);
#endif
    if (niat_current == slot) niat_current = -1;
}

/* Cari nilai header (tanpa peduli huruf besar/kecil) di blok header. */
static const char *niat_header(const char *h, const char *end, const char *name) {
    size_t n = strlen(name);
    const char *p = strstr(h, "\r\n");
    while (p && p < end) {
        p += 2;
        if (niat_strncasecmp(p, name, n) == 0 && p[n] == ':') {
            p += n + 1;
            while (*p == ' ' || *p == '\t') p++;
            return p;
        }
        p = strstr(p, "\r\n");
    }
    return NULL;
}

/* Tentukan apakah buffer sudah berisi satu request utuh.
 * Return -1 jika request tidak bisa dilayani dan koneksi harus ditutup. */
static int niat_parse(NiatConn *c) {
    c->req_len = 0;
    c->buf[c->len] = '\0';
    char *end = strstr(c->buf, "\r\n\r\n");
    if (!end) return c->len >= NIAT_REQMAX ? -1 : 0;
    size_t hlen = (size_t)(end - c->buf) + 4;
    if (niat_header(c->buf, end, "Transfer-Encoding")) return -1;
    size_t body = 0;
    const char *cl = niat_header(c->buf, end, "Content-Length");
    if (cl) {
        if (*cl < '0' || *cl > '9') return -1;
        unsigned long v = strtoul(cl, NULL, 10);
        if (v > NIAT_REQMAX - hlen) return -1;
        body = (size_t)v;
    }
    if (c->len < hlen + body) return 0;
    c->req_len = hlen + body;

    const char *eol = strstr(c->buf, "\r\n");
    int v11 = eol - c->buf >= 8 && strncmp(eol - 8, "HTTP/1.1", 8) == 0;
    const char *cn = niat_header(c->buf, end, "Connection");
    c->keep = v11 ? !(cn && niat_strncasecmp(cn, "close", 5) == 0)
                  : (cn && niat_strncasecmp(cn, "keep-alive", 10) == 0);
    c->head = strncmp(c->buf, "HEAD ", 5) == 0;
    return 0;
}

static long niat_http_listen(long port) {
#ifdef _WIN32
    if (niat_wsa_init() != 0) return -1;
    if (niat_listener_count >= NIAT_MAX_LISTENERS) return -1;
#else
    signal(SIGPIPE, SIG_IGN);   /* klien putus tidak boleh mematikan server */
#endif
    niat_sock_t srv = socket(AF_INET, SOCK_STREAM, 0);
    if (srv == NIAT_INVALID_SOCK) return -1;
    int opt = 1;
    setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, (const char *)&opt, sizeof(opt));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons((uint16_t)port);
    if (bind(srv, (struct sockaddr *)&addr, sizeof(addr)) < 0 || listen(srv, 1024) < 0) {
        niat_sock_perror("[Niat HTTP] gagal listen");
        niat_sock_close(srv);
        exit(1);
    }
    niat_set_nonblock(srv);
#ifdef _WIN32
    int idx = niat_listener_count++;
    niat_listeners[idx] = srv;
    return (long)idx;
#else
    return (long)srv;
#endif
}

static void niat_evict_idle(void) {
    int old = -1;
    for (int slot = 0; slot <= niat_maxfd; slot++)
        if (niat_conn[slot].buf && !niat_conn[slot].req_len &&
            (old < 0 || niat_conn[slot].last < niat_conn[old].last)) old = slot;
    niat_drop(old);
}

static void niat_accept_all(niat_sock_t srv) {
    for (;;) {
        niat_sock_t cli = accept(srv, NULL, NULL);
        if (cli == NIAT_INVALID_SOCK) {
            int err = niat_sock_errno();
            if (err == NIAT_E_INTR || err == NIAT_E_ABORTED) continue;
            if (err == NIAT_E_MFILE || err == NIAT_E_NFILE) niat_evict_idle();
            return;
        }
#ifdef _WIN32
        int slot = niat_slot_alloc();
        if (slot < 0) { niat_sock_close(cli); continue; }
#else
        if (cli >= NIAT_MAXFD) { niat_sock_close(cli); continue; }
        int slot = cli;
#endif
        char *buf = (char *)malloc(NIAT_REQMAX + 1);
        if (!buf) {
            niat_sock_close(cli);
#ifdef _WIN32
            niat_slot_release(slot);
#endif
            return;
        }
#ifdef _WIN32
        niat_set_nonblock(cli);
#endif
        int one = 1;
        setsockopt(cli, IPPROTO_TCP, TCP_NODELAY, (const char *)&one, sizeof(one));
        niat_set_sndtimeo(cli, NIAT_SEND_SEC);
        memset(&niat_conn[slot], 0, sizeof(NiatConn));
#ifdef _WIN32
        niat_conn[slot].sock = cli;
#endif
        niat_conn[slot].buf = buf;
        niat_conn[slot].last = niat_now();
#ifndef _WIN32
        if (slot > niat_maxfd) niat_maxfd = slot;
#endif
    }
}

static void niat_read(int slot) {
    if (slot < 0 || slot >= NIAT_MAXFD || !niat_conn[slot].buf) return;
    NiatConn *c = &niat_conn[slot];
    if (c->len >= NIAT_REQMAX) { niat_drop(slot); return; }
#ifdef _WIN32
    int n = niat_recv_nb(c->sock, c->buf + c->len, NIAT_REQMAX - c->len);
#else
    ssize_t n = niat_recv_nb(slot, c->buf + c->len, NIAT_REQMAX - c->len);
#endif
    if (n < 0) {
        int err = niat_sock_errno();
        if (err != NIAT_E_AGAIN && err != NIAT_E_WOULDBLOCK && err != NIAT_E_INTR) niat_drop(slot);
        return;
    }
    if (n == 0) c->eof = 1;
    c->len += (size_t)n;
    c->last = niat_now();
    if (niat_parse(c) < 0 || (c->eof && !c->req_len)) niat_drop(slot);
}

/* Kembalikan slot klien (Linux: fd) yang request-nya sudah utuh. */
static long niat_http_accept(long srv) {
    static niat_pollfd_t pf[NIAT_MAXFD + 1];
#ifdef _WIN32
    static int pf_slot[NIAT_MAXFD + 1];
    if (srv < 0 || srv >= niat_listener_count) return -1;
    niat_sock_t srv_sock = niat_listeners[srv];
#else
    niat_sock_t srv_sock = (niat_sock_t)srv;
#endif
    /* request sebelumnya tidak dijawab program: tutup supaya tidak berulang */
    if (niat_current >= 0) niat_drop(niat_current);

    for (;;) {
        /* satu putaran: layani semua yang siap sebelum poll lagi (adil) */
        while (niat_cursor <= niat_maxfd) {
            int slot = niat_cursor++;
            if (niat_conn[slot].buf && niat_conn[slot].req_len) return niat_current = slot;
        }
        niat_cursor = 0;

        int n = 0, ready = 0;
        time_t now = niat_now();
        pf[n].fd = srv_sock; pf[n].events = NIAT_POLL_IN; pf[n].revents = 0;
#ifdef _WIN32
        pf_slot[n] = -1;
#endif
        n++;
        for (int slot = 0; slot <= niat_maxfd; slot++) {
            NiatConn *c = &niat_conn[slot];
            if (!c->buf) continue;
            if (c->req_len) { ready = 1; continue; }
            if (now - c->last > NIAT_IDLE_SEC) { niat_drop(slot); continue; }
            pf[n].fd = niat_slot_sock(slot); pf[n].events = NIAT_POLL_IN; pf[n].revents = 0;
#ifdef _WIN32
            pf_slot[n] = slot;
#endif
            n++;
        }
        if (niat_poll(pf, n, ready ? 0 : 1000) < 0) {
            if (niat_sock_errno() == NIAT_E_INTR) continue;
            niat_sock_perror("[Niat HTTP] poll");
            exit(1);
        }
        for (int i = 1; i < n; i++) {
            if (pf[i].revents) {
#ifdef _WIN32
                niat_read(pf_slot[i]);
#else
                niat_read(pf[i].fd);
#endif
            }
        }
        if (pf[0].revents) niat_accept_all(srv_sock);
    }
}

static const char *niat_http_path(long cli) {
    static char path[1024];
    if (cli < 0 || cli >= NIAT_MAXFD || !niat_conn[cli].req_len) return "/";
    const char *buf = niat_conn[cli].buf;
    const char *eol = strstr(buf, "\r\n");
    const char *sp1 = strchr(buf, ' ');
    if (!sp1 || sp1 > eol) return "/";
    sp1++;
    const char *sp2 = strchr(sp1, ' ');
    if (!sp2 || sp2 > eol) return "/";
    size_t len = (size_t)(sp2 - sp1);
    if (len >= sizeof(path)) len = sizeof(path) - 1;
    memcpy(path, sp1, len);
    path[len] = '\0';
    char *q = strchr(path, '?');
    if (q) *q = '\0';
    return path;
}

static const char *niat_http_reason(long code) {
    if (code == 200) return "OK";
    if (code == 201) return "Created";
    if (code == 301) return "Moved Permanently";
    if (code == 302) return "Found";
    if (code == 400) return "Bad Request";
    if (code == 403) return "Forbidden";
    if (code == 404) return "Not Found";
    if (code == 500) return "Internal Server Error";
    return "OK";
}

static int niat_http_send_all(int cli, const char *buf, size_t len, int flags) {
    niat_sock_t s = niat_slot_sock(cli);
    size_t off = 0;
    while (off < len) {
#ifdef _WIN32
        int n = niat_send_chunk(s, buf + off, len - off, flags);
#else
        ssize_t n = niat_send_chunk(s, buf + off, len - off, flags);
#endif
        if (n < 0 && niat_sock_errno() == NIAT_E_INTR) continue;
        if (n <= 0) return -1;
        off += (size_t)n;
    }
    return 0;
}

static void niat_http_respond(int cli, long code, const char *ctype, const char *body,
                              size_t blen, const char *extra) {
    if (cli < 0 || cli != niat_current) return;   /* sudah dijawab / sudah putus */
    NiatConn *c = &niat_conn[cli];
    char hdr[1024];
    if (!extra) extra = "";
    int need_crlf = extra[0] != '\0' && extra[strlen(extra) - 1] != '\n';
    int keep = c->keep && !c->eof;
    int hlen = snprintf(
        hdr, sizeof(hdr),
        "HTTP/1.1 %ld %s\r\n"
        "Content-Type: %s\r\n"
        "Content-Length: %zu\r\n"
        "X-Powered-By: Niat\r\n"
        "%s%s"
        "Connection: %s\r\n\r\n",
        code, niat_http_reason(code), ctype, blen, extra, need_crlf ? "\r\n" : "",
        keep ? "keep-alive" : "close");
    if (hlen <= 0 || (size_t)hlen >= sizeof(hdr)) { niat_drop(cli); return; }
    if (c->head) blen = 0;

    int err;
    if ((size_t)hlen + blen <= sizeof(hdr)) {     /* respons kecil: satu send() */
        memcpy(hdr + hlen, body, blen);
        err = niat_http_send_all(cli, hdr, (size_t)hlen + blen, 0);
    } else {
        err = niat_http_send_all(cli, hdr, (size_t)hlen, blen ? MSG_MORE : 0);
        if (!err) err = niat_http_send_all(cli, body, blen, 0);
    }
    if (err || !keep) { niat_drop(cli); return; }

    c->len -= c->req_len;                          /* sisakan request pipelining */
    memmove(c->buf, c->buf + c->req_len, c->len);
    c->last = niat_now();
    niat_current = -1;
    if (niat_parse(c) < 0) niat_drop(cli);
}

static long niat_http_send_full(long cli, long code, const char *ctype, const char *body, const char *extra_hdr) {
    char ct[256];
    snprintf(ct, sizeof(ct), "%s; charset=utf-8", ctype);
    niat_http_respond((int)cli, code, ct, body, strlen(body), extra_hdr);
    return 0;
}

static long niat_http_send(long cli, const char *ctype, const char *body) {
    return niat_http_send_full(cli, 200, ctype, body, "");
}

static int niat_hex_nib(char ch) {
    if (ch >= '0' && ch <= '9') return ch - '0';
    if (ch >= 'a' && ch <= 'f') return 10 + (ch - 'a');
    if (ch >= 'A' && ch <= 'F') return 10 + (ch - 'A');
    return -1;
}

static int niat_http_has_traversal(const char *path) {
    if (!path || !*path) return 1;
    if (strstr(path, "..") != NULL) return 1;
    if (strchr(path, '\\') != NULL || strchr(path, ':') != NULL) return 1;
    for (const char *p = path; *p; p++) {
        if (*p == '%' && p[1] && p[2]) {
            int hi = niat_hex_nib(p[1]);
            int lo = niat_hex_nib(p[2]);
            if (hi >= 0 && lo >= 0) {
                int val = (hi << 4) | lo;
                if (val == '.' || val == '/' || val == '\\') return 1;
            }
        }
    }
    return 0;
}

static long niat_http_send_file(long cli, const char *filepath, const char *ctype) {
    if (niat_http_has_traversal(filepath)) {
        return niat_http_send_full(cli, 403, "text/plain", "Forbidden", "");
    }
    struct stat st;
    if (stat(filepath, &st) != 0 || S_ISDIR(st.st_mode)) {
        return niat_http_send_full(cli, 404, "text/html", "<h1>404 Not Found</h1><p>File tidak ditemukan.</p>", "");
    }
    FILE *f = fopen(filepath, "rb");
    if (!f) {
        return niat_http_send_full(cli, 404, "text/html", "<h1>404 Not Found</h1><p>File tidak ditemukan.</p>", "");
    }
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    fseek(f, 0, SEEK_SET);
    char *data = sz < 0 ? NULL : (char *)malloc((size_t)sz + 1);
    if (!data) {
        fclose(f);
        return niat_http_send_full(cli, 500, "text/plain", "Gagal membaca file", "");
    }
    size_t nr = fread(data, 1, (size_t)sz, f);
    fclose(f);
    char ct[256];
    snprintf(ct, sizeof(ct), "%s; charset=utf-8", ctype);
    niat_http_respond((int)cli, 200, ct, data, nr, "");
    free(data);
    return 0;
}

static const char *niat_mime_type(const char *path) {
    const char *dot = strrchr(path, '.');
    if (!dot) return "application/octet-stream";
    if (strcmp(dot, ".html") == 0 || strcmp(dot, ".htm") == 0) return "text/html; charset=utf-8";
    if (strcmp(dot, ".css") == 0) return "text/css; charset=utf-8";
    if (strcmp(dot, ".js") == 0 || strcmp(dot, ".mjs") == 0) return "application/javascript; charset=utf-8";
    if (strcmp(dot, ".json") == 0) return "application/json; charset=utf-8";
    if (strcmp(dot, ".webmanifest") == 0) return "application/manifest+json; charset=utf-8";
    if (strcmp(dot, ".wasm") == 0) return "application/wasm";
    if (strcmp(dot, ".svg") == 0) return "image/svg+xml";
    if (strcmp(dot, ".png") == 0) return "image/png";
    if (strcmp(dot, ".jpg") == 0 || strcmp(dot, ".jpeg") == 0) return "image/jpeg";
    if (strcmp(dot, ".webp") == 0) return "image/webp";
    if (strcmp(dot, ".ico") == 0) return "image/x-icon";
    if (strcmp(dot, ".txt") == 0) return "text/plain; charset=utf-8";
    if (strcmp(dot, ".xml") == 0) return "application/xml; charset=utf-8";
    return "application/octet-stream";
}

static long niat_http_send_static(long cli, const char *root_dir, const char *req_path) {
    if (!req_path || req_path[0] == '\0') req_path = "/";
    if (req_path[0] != '/' || niat_http_has_traversal(req_path)) {
        return niat_http_send_full(cli, 403, "text/plain", "Forbidden", "");
    }

    char norm_path[1024];
    size_t nlen = strlen(req_path);
    if (nlen >= sizeof(norm_path)) {
        return niat_http_send_full(cli, 403, "text/plain", "Forbidden", "");
    }
    memcpy(norm_path, req_path, nlen + 1);
    for (size_t i = 0; i < nlen; i++) {
        if (norm_path[i] == '\\') norm_path[i] = '/';
    }
    req_path = norm_path;

    char full[2048];
    if (strcmp(req_path, "/") == 0) {
        snprintf(full, sizeof(full), "%s/index.html", root_dir);
    } else {
        snprintf(full, sizeof(full), "%s%s", root_dir, req_path);
    }

    struct stat st;
    if (stat(full, &st) != 0 || S_ISDIR(st.st_mode)) {
        // Fallback SPA jika URL tanpa ekstensi file
        const char *slash = strrchr(req_path, '/');
        const char *base = slash ? slash + 1 : req_path;
        if (!strchr(base, '.')) {
            snprintf(full, sizeof(full), "%s/index.html", root_dir);
            if (stat(full, &st) != 0 || S_ISDIR(st.st_mode)) {
                return niat_http_send_full(cli, 404, "text/html", "<h1>404 Not Found</h1>", "");
            }
        } else {
            return niat_http_send_full(cli, 404, "text/html", "<h1>404 Not Found</h1>", "");
        }
    }

    FILE *f = fopen(full, "rb");
    if (!f) {
        return niat_http_send_full(cli, 404, "text/html", "<h1>404 Not Found</h1>", "");
    }
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    fseek(f, 0, SEEK_SET);
    if (sz < 0) {
        fclose(f);
        return niat_http_send_full(cli, 500, "text/plain", "Gagal membaca file", "");
    }
    char *data = (char *)malloc((size_t)sz + 1);
    if (!data) {
        fclose(f);
        return niat_http_send_full(cli, 500, "text/plain", "Memori tidak cukup", "");
    }
    size_t nr = fread(data, 1, (size_t)sz, f);
    fclose(f);

    niat_http_respond((int)cli, 200, niat_mime_type(full), data, nr, "");
    free(data);
    return 0;
}
