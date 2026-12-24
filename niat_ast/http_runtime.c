/* Runtime HTTP Niat: satu thread, poll(), keep-alive. */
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

#define NIAT_MAXFD    4096   /* fd tertinggi yang dilayani */
#define NIAT_REQMAX   8192   /* ukuran maksimum satu request (header + body) */
#define NIAT_IDLE_SEC 10     /* koneksi diam ditutup setelah ini */
#define NIAT_SEND_SEC 5      /* batas kirim untuk klien lambat */

typedef struct {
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

static time_t niat_now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec;
}

static void niat_drop(int fd) {
    if (fd < 0 || fd >= NIAT_MAXFD || !niat_conn[fd].buf) return;
    free(niat_conn[fd].buf);
    memset(&niat_conn[fd], 0, sizeof(NiatConn));
    close(fd);
    if (niat_current == fd) niat_current = -1;
}

/* Cari nilai header (tanpa peduli huruf besar/kecil) di blok header. */
static const char *niat_header(const char *h, const char *end, const char *name) {
    size_t n = strlen(name);
    const char *p = strstr(h, "\r\n");
    while (p && p < end) {
        p += 2;
        if (strncasecmp(p, name, n) == 0 && p[n] == ':') {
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
    c->keep = v11 ? !(cn && strncasecmp(cn, "close", 5) == 0)
                  : (cn && strncasecmp(cn, "keep-alive", 10) == 0);
    c->head = strncmp(c->buf, "HEAD ", 5) == 0;
    return 0;
}

static long niat_http_listen(long port) {
    signal(SIGPIPE, SIG_IGN);   /* klien putus tidak boleh mematikan server */
    int srv = socket(AF_INET, SOCK_STREAM, 0);
    if (srv < 0) return -1;
    int opt = 1;
    setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons((uint16_t)port);
    if (bind(srv, (struct sockaddr *)&addr, sizeof(addr)) < 0 || listen(srv, 1024) < 0) {
        perror("[Niat HTTP] gagal listen");
        close(srv);
        exit(1);
    }
    fcntl(srv, F_SETFL, fcntl(srv, F_GETFL, 0) | O_NONBLOCK);
    return (long)srv;
}

static void niat_evict_idle(void) {
    int old = -1;
    for (int fd = 0; fd <= niat_maxfd; fd++)
        if (niat_conn[fd].buf && !niat_conn[fd].req_len &&
            (old < 0 || niat_conn[fd].last < niat_conn[old].last)) old = fd;
    niat_drop(old);
}

static void niat_accept_all(int srv) {
    for (;;) {
        int cli = accept(srv, NULL, NULL);
        if (cli < 0) {
            if (errno == EINTR || errno == ECONNABORTED) continue;
            if (errno == EMFILE || errno == ENFILE) niat_evict_idle();
            return;
        }
        if (cli >= NIAT_MAXFD) { close(cli); continue; }
        char *buf = (char *)malloc(NIAT_REQMAX + 1);
        if (!buf) { close(cli); return; }
        int one = 1;
        setsockopt(cli, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
        struct timeval tv = { NIAT_SEND_SEC, 0 };
        setsockopt(cli, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        memset(&niat_conn[cli], 0, sizeof(NiatConn));
        niat_conn[cli].buf = buf;
        niat_conn[cli].last = niat_now();
        if (cli > niat_maxfd) niat_maxfd = cli;
    }
}

static void niat_read(int fd) {
    NiatConn *c = &niat_conn[fd];
    ssize_t n = recv(fd, c->buf + c->len, NIAT_REQMAX - c->len, MSG_DONTWAIT);
    if (n < 0) {
        if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) niat_drop(fd);
        return;
    }
    if (n == 0) c->eof = 1;
    c->len += (size_t)n;
    c->last = niat_now();
    if (niat_parse(c) < 0 || (c->eof && !c->req_len)) niat_drop(fd);
}

/* Kembalikan fd klien yang request-nya sudah utuh. */
static long niat_http_accept(long srv) {
    static struct pollfd pf[NIAT_MAXFD + 1];
    /* request sebelumnya tidak dijawab program: tutup supaya tidak berulang */
    if (niat_current >= 0) niat_drop(niat_current);

    for (;;) {
        /* satu putaran: layani semua yang siap sebelum poll lagi (adil) */
        while (niat_cursor <= niat_maxfd) {
            int fd = niat_cursor++;
            if (niat_conn[fd].buf && niat_conn[fd].req_len) return niat_current = fd;
        }
        niat_cursor = 0;

        int n = 0, ready = 0;
        time_t now = niat_now();
        pf[n].fd = (int)srv; pf[n].events = POLLIN; pf[n].revents = 0; n++;
        for (int fd = 0; fd <= niat_maxfd; fd++) {
            NiatConn *c = &niat_conn[fd];
            if (!c->buf) continue;
            if (c->req_len) { ready = 1; continue; }
            if (now - c->last > NIAT_IDLE_SEC) { niat_drop(fd); continue; }
            pf[n].fd = fd; pf[n].events = POLLIN; pf[n].revents = 0; n++;
        }
        if (poll(pf, (nfds_t)n, ready ? 0 : 1000) < 0) {
            if (errno == EINTR) continue;
            perror("[Niat HTTP] poll");
            exit(1);
        }
        for (int i = 1; i < n; i++)
            if (pf[i].revents) niat_read(pf[i].fd);
        if (pf[0].revents) niat_accept_all((int)srv);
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
    size_t off = 0;
    while (off < len) {
        ssize_t n = send(cli, buf + off, len - off, flags | MSG_NOSIGNAL);
        if (n < 0 && errno == EINTR) continue;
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

static long niat_http_send_file(long cli, const char *filepath, const char *ctype) {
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
    if (strstr(req_path, "..")) {
        return niat_http_send_full(cli, 403, "text/plain", "Forbidden", "");
    }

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
