/*
 * odm-render: draws frame-protocol v1 documents (docs/frame-protocol.md)
 * straight to the screen. DRM/KMS dumb buffer, falling back to fbdev.
 * No libraries beyond libc; text via stb_truetype (public domain, fetched at
 * build time by scripts/build_renderer.py).
 *
 *   odm-render --url http://HOST:PORT/frame [--font-dir DIR]
 *              [--brightness PCT] [--backlight-power RAW:MW,...] [--theme NAME]
 *              [--state FILE] [--touch DEV|none]
 *   odm-render --in frame.json --out shot.ppm [--size 1080x1920] [--age SEC]
 *
 * The second form renders once to a PPM file, for tests and screenshots;
 * add --screen settings|battery to render another card instead.
 *
 * Display power and look are device policy, not frame content: --brightness
 * sets the backlight (first /sys/class/backlight device) as a percent of
 * max_brightness, and --theme picks dark, light or epaper. The screen turns
 * off on demand (power key, or "Turn off now" in settings) and back on with
 * a touch, the power key, or a widget that newly turns "crit".
 *
 * Cards: the dashboard's pages, the device's own battery, and settings, in a
 * row that a horizontal swipe moves through; dots at the bottom show where
 * you are. Nothing moves on its own. A status bar on every card shows the
 * time, the Wi-Fi link and the battery charge. Settings shows brightness
 * colored by what each level costs (from --backlight-power, the device's
 * measured whole-device draw at raw backlight levels) and the theme. Changes
 * are saved to --state FILE (default /var/lib/odm-render/settings), which
 * overrides --brightness and --theme. Touch is the first direct-touch evdev
 * device (--touch DEV).
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <netdb.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <dirent.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define STB_TRUETYPE_IMPLEMENTATION
#define STBTT_STATIC
#include "stb_truetype.h"

#ifdef __linux__
#include <linux/fb.h>
#include <linux/input.h>
#include <linux/kd.h>
#include <linux/genetlink.h>
#include <linux/netlink.h>
#include <linux/nl80211.h>
#include <sys/time.h>
#include <sys/ioctl.h>
#include <drm/drm.h>
#include <drm/drm_mode.h>
#endif

#define MAX_FRAME (64 * 1024)

static const char *progname = "odm-render";

static void die(const char *msg) {
    fprintf(stderr, "%s: %s: %s\n", progname, msg, errno ? strerror(errno) : "error");
    exit(1);
}

/* ------------------------------------------------------------------ JSON */

enum { J_NULL, J_BOOL, J_NUM, J_STR, J_ARR, J_OBJ };

typedef struct J {
    int type;
    double num;
    const char *str;  /* J_STR value, decoded UTF-8 */
    const char *key;  /* member name inside an object */
    struct J *kid, *next;
} J;

#define MAX_NODES 4096
static J nodes[MAX_NODES];
static int nnodes;
static char strbuf[MAX_FRAME];
static size_t strpos;
static const char *jp;

static void ws(void) { while (*jp == ' ' || *jp == '\t' || *jp == '\n' || *jp == '\r') jp++; }

static void put_utf8(unsigned cp) {
    if (strpos + 4 >= sizeof strbuf) return;
    if (cp < 0x80) strbuf[strpos++] = cp;
    else if (cp < 0x800) { strbuf[strpos++] = 0xC0 | cp >> 6; strbuf[strpos++] = 0x80 | (cp & 63); }
    else if (cp < 0x10000) { strbuf[strpos++] = 0xE0 | cp >> 12; strbuf[strpos++] = 0x80 | (cp >> 6 & 63); strbuf[strpos++] = 0x80 | (cp & 63); }
    else { strbuf[strpos++] = 0xF0 | cp >> 18; strbuf[strpos++] = 0x80 | (cp >> 12 & 63); strbuf[strpos++] = 0x80 | (cp >> 6 & 63); strbuf[strpos++] = 0x80 | (cp & 63); }
}

static const char *jstring(void) {
    if (*jp != '"') return NULL;
    jp++;
    char *out = strbuf + strpos;
    while (*jp && *jp != '"') {
        if (strpos + 5 >= sizeof strbuf) return NULL;
        if (*jp != '\\') { strbuf[strpos++] = *jp++; continue; }
        jp++;
        char c = *jp++;
        switch (c) {
        case 'n': strbuf[strpos++] = '\n'; break;
        case 't': strbuf[strpos++] = '\t'; break;
        case 'r': case 'b': case 'f': break;
        case 'u': {
            unsigned cp = 0;
            for (int i = 0; i < 4; i++) {
                char h = *jp++;
                cp = cp * 16 + (h >= '0' && h <= '9' ? h - '0' : (h | 32) - 'a' + 10);
            }
            if (cp >= 0xD800 && cp < 0xDC00 && jp[0] == '\\' && jp[1] == 'u') {
                unsigned lo = 0;
                jp += 2;
                for (int i = 0; i < 4; i++) {
                    char h = *jp++;
                    lo = lo * 16 + (h >= '0' && h <= '9' ? h - '0' : (h | 32) - 'a' + 10);
                }
                cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
            }
            put_utf8(cp);
            break;
        }
        default: strbuf[strpos++] = c;
        }
    }
    if (*jp != '"') return NULL;
    jp++;
    strbuf[strpos++] = 0;
    return out;
}

static J *jvalue(int depth) {
    if (nnodes >= MAX_NODES || depth > 16) return NULL;
    J *n = &nodes[nnodes++];
    memset(n, 0, sizeof *n);
    ws();
    if (*jp == '{' || *jp == '[') {
        int obj = *jp == '{';
        n->type = obj ? J_OBJ : J_ARR;
        jp++;
        J **tail = &n->kid;
        ws();
        if (*jp == (obj ? '}' : ']')) { jp++; return n; }
        for (;;) {
            const char *key = NULL;
            if (obj) {
                ws();
                if (!(key = jstring())) return NULL;
                ws();
                if (*jp++ != ':') return NULL;
            }
            J *k = jvalue(depth + 1);
            if (!k) return NULL;
            k->key = key;
            *tail = k;
            tail = &k->next;
            ws();
            if (*jp == ',') { jp++; continue; }
            if (*jp++ != (obj ? '}' : ']')) return NULL;
            return n;
        }
    }
    if (*jp == '"') { n->type = J_STR; return (n->str = jstring()) ? n : NULL; }
    if (!strncmp(jp, "null", 4)) { jp += 4; n->type = J_NULL; return n; }
    if (!strncmp(jp, "true", 4)) { jp += 4; n->type = J_BOOL; n->num = 1; return n; }
    if (!strncmp(jp, "false", 5)) { jp += 5; n->type = J_BOOL; return n; }
    char *end;
    n->num = strtod(jp, &end);
    if (end == jp) return NULL;
    jp = end;
    n->type = J_NUM;
    return n;
}

static J *jparse(const char *text) {
    nnodes = 0;
    strpos = 0;
    jp = text;
    J *root = jvalue(0);
    return root && root->type == J_OBJ ? root : NULL;
}

static J *jget(J *obj, const char *key) {
    for (J *k = obj ? obj->kid : NULL; k; k = k->next)
        if (k->key && !strcmp(k->key, key)) return k;
    return NULL;
}

static const char *jstr(J *obj, const char *key, const char *dflt) {
    J *v = jget(obj, key);
    return v && v->type == J_STR ? v->str : dflt;
}

static double jnum(J *obj, const char *key, double dflt) {
    J *v = jget(obj, key);
    return v && v->type == J_NUM ? v->num : dflt;
}

/* ------------------------------------------------------------------ HTTP */
#ifdef __linux__

typedef struct { char host[256], port[8], path[512]; } Url;

static int parse_url(const char *s, Url *u) {
    if (strncmp(s, "http://", 7)) return -1;
    s += 7;
    const char *slash = strchr(s, '/');
    if (!slash) slash = s + strlen(s);
    const char *colon = memchr(s, ':', slash - s);
    size_t hl = (colon ? colon : slash) - s;
    if (!hl || hl >= sizeof u->host) return -1;
    memcpy(u->host, s, hl);
    u->host[hl] = 0;
    snprintf(u->port, sizeof u->port, "%.*s", colon ? (int)(slash - colon - 1) : 2, colon ? colon + 1 : "80");
    snprintf(u->path, sizeof u->path, "%s", *slash ? slash : "/");
    return 0;
}

/* GET with If-None-Match. Returns HTTP status, or -1 with *err set. */
static int http_get(const Url *u, char *etag, size_t etag_len, char *body, size_t body_len, const char **err) {
    static char buf[MAX_FRAME + 4096];
    struct addrinfo hints = {.ai_socktype = SOCK_STREAM}, *ai;
    if (getaddrinfo(u->host, u->port, &hints, &ai)) { *err = "cannot resolve host"; return -1; }
    int fd = socket(ai->ai_family, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0) { freeaddrinfo(ai); *err = "socket failed"; return -1; }
    int rc = connect(fd, ai->ai_addr, ai->ai_addrlen);
    freeaddrinfo(ai);
    struct pollfd pfd = {.fd = fd, .events = POLLOUT};
    int soerr = 0;
    socklen_t sl = sizeof soerr;
    if (rc < 0 && (errno != EINPROGRESS || poll(&pfd, 1, 3000) != 1 ||
                   getsockopt(fd, SOL_SOCKET, SO_ERROR, &soerr, &sl) || soerr)) {
        close(fd);
        *err = soerr == ECONNREFUSED ? "connection refused" : "cannot connect";
        return -1;
    }
    int n = snprintf(buf, sizeof buf, "GET %s HTTP/1.0\r\nHost: %s\r\nUser-Agent: odm-render/1\r\n%s%s%s\r\n",
                     u->path, u->host, *etag ? "If-None-Match: " : "", etag, *etag ? "\r\n" : "");
    if (write(fd, buf, n) != n) { close(fd); *err = "send failed"; return -1; }
    size_t len = 0;
    pfd.events = POLLIN;
    for (;;) {
        if (poll(&pfd, 1, 5000) != 1) { close(fd); *err = "timeout"; return -1; }
        ssize_t r = read(fd, buf + len, sizeof buf - 1 - len);
        if (r < 0 && errno == EAGAIN) continue;
        if (r <= 0) break;
        len += r;
        if (len == sizeof buf - 1) { close(fd); *err = "frame too large"; return -1; }
    }
    close(fd);
    buf[len] = 0;
    int status;
    if (sscanf(buf, "HTTP/%*s %d", &status) != 1) { *err = "bad response"; return -1; }
    char *hdr_end = strstr(buf, "\r\n\r\n");
    if (!hdr_end) { *err = "bad response"; return -1; }
    *hdr_end = 0;
    for (char *line = strstr(buf, "\r\n"); line; line = strstr(line + 2, "\r\n")) {
        if (!strncasecmp(line + 2, "ETag:", 5)) {
            char *v = line + 7;
            while (*v == ' ') v++;
            size_t vl = strcspn(v, "\r");
            if (status == 200 && vl < etag_len) { memcpy(etag, v, vl); etag[vl] = 0; }
        }
    }
    if (status == 200) {
        size_t bl = len - (hdr_end + 4 - buf);
        if (bl >= body_len) { *err = "frame too large"; return -1; }
        memcpy(body, hdr_end + 4, bl);
        body[bl] = 0;
    } else if (status != 304) {
        *err = "unexpected HTTP status";
    }
    return status;
}
#endif

/* ------------------------------------------------------------ drawing */

typedef struct { uint32_t *px; int w, h, stride; } Canvas;

enum { ST_NONE, ST_OK, ST_WARN, ST_CRIT, ST_IDLE, ST_UNKNOWN };

/* Themes: the only colors the renderer may draw. Roles and rules live in
 * docs/theme.md; scripts/check_theme.py parses this table and rejects any
 * other color. mono themes (e-paper) can't rely on hue, so warn and crit
 * also change shape: warn gets a full-height black band, crit an inverted card.
 * cyber themes draw chamfered, outlined panels, segmented meters, glowing
 * sparklines and upper-case titles; the rules on color and size are the same. */
typedef struct {
    const char *name;
    int mono, cyber;
    uint32_t bg, card, line, text, dim, ok, caution, warn, hot, crit, idle, accent, edge;
} Theme;
static const Theme themes[] = {
    {.name = "dark", .mono = 0,
     .bg = 0x0b0d10, .card = 0x171b21, .line = 0x2a3038, .text = 0xe9edf2, .dim = 0x8a94a0,
     .ok = 0x3ccf7a, .caution = 0xd8d443, .warn = 0xf2b233, .hot = 0xff8a3d, .crit = 0xff5a52, .idle = 0x6f8fb8,
     .accent = 0xe9edf2, .edge = 0x2a3038},
    {.name = "light", .mono = 0,
     .bg = 0xeef0f3, .card = 0xffffff, .line = 0xd3d8de, .text = 0x14181d, .dim = 0x5a6370,
     .ok = 0x17793f, .caution = 0x6e6a00, .warn = 0x985700, .hot = 0xb04400, .crit = 0xc0281f, .idle = 0x3a5f8f,
     .accent = 0x14181d, .edge = 0xd3d8de},
    {.name = "epaper", .mono = 1,
     .bg = 0xffffff, .card = 0xeeeeee, .line = 0xbbbbbb, .text = 0x000000, .dim = 0x444444,
     .ok = 0x555555, .caution = 0x555555, .warn = 0x000000, .hot = 0x222222, .crit = 0x000000, .idle = 0x666666,
     .accent = 0x000000, .edge = 0xbbbbbb},
    {.name = "cyberpunk", .mono = 0, .cyber = 1,
     .bg = 0x07060d, .card = 0x110f1f, .line = 0x2b2748, .text = 0xeaf6ff, .dim = 0x9a92c8,
     .ok = 0x18f0b0, .caution = 0xe6f53a, .warn = 0xffb21e, .hot = 0xff7a33, .crit = 0xff3d6e, .idle = 0x4fa8ff,
     .accent = 0x00e5ff, .edge = 0x7a2ee0},
};
enum { NTHEMES = sizeof themes / sizeof *themes };
/* The clock card's own face, whatever the theme: a classic digital clock,
 * white on black. Not a choice in settings; check_theme.py checks it on the
 * clock card. mono, so states keep their shapes. */
static const Theme clock_face =
    {.name = "clock", .mono = 1,
     .bg = 0x000000, .card = 0x000000, .line = 0x404040, .text = 0xffffff, .dim = 0xc8c8c8,
     .ok = 0xc8c8c8, .caution = 0xffffff, .warn = 0xffffff, .hot = 0xffffff, .crit = 0xffffff, .idle = 0xa0a0a0,
     .accent = 0xffffff, .edge = 0x404040};
static const Theme *th = &themes[0];
static int theme_find(const char *name) {
    for (int i = 0; i < NTHEMES; i++)
        if (!strcmp(themes[i].name, name)) return i;
    return -1;
}
#define C_BG (th->bg)           /* screen background */
#define C_CARD (th->card)       /* card and panel surface */
#define C_LINE (th->line)       /* dividers, bar tracks, buttons; also disabled text */
#define C_TEXT (th->text)       /* values, titles, button labels */
#define C_DIM (th->dim)         /* labels, units, help text */
#define C_OK (th->ok)           /* state ok; cost "same as darkest" */
#define C_CAUTION (th->caution) /* cost band 2 */
#define C_WARN (th->warn)       /* state warn; stale badge; cost band 3 */
#define C_HOT (th->hot)         /* cost band 4 */
#define C_CRIT (th->crit)       /* state crit; cost band 5 */
#define C_IDLE (th->idle)       /* state idle */
#define C_UNKNOWN C_DIM         /* state unknown */
#define C_ACCENT (th->accent)   /* titles, chosen button; text elsewhere */
#define C_EDGE (th->edge)       /* panel outlines and rules; line elsewhere */
/* A quarter of the way from the background to c: stale screen, unlit segments. */
static uint32_t shade(uint32_t c) {
    uint32_t o = 0;
    for (int sh = 0; sh <= 16; sh += 8) {
        int b = C_BG >> sh & 255, x = c >> sh & 255;
        o |= (uint32_t)(b + (x - b) / 4) << sh;
    }
    return o;
}
#define SHADE(c) shade(c)

static uint32_t state_color(int st) {
    switch (st) {
    case ST_OK: return C_OK;
    case ST_WARN: return C_WARN;
    case ST_CRIT: return C_CRIT;
    case ST_IDLE: return C_IDLE;
    case ST_UNKNOWN: return C_UNKNOWN;
    }
    return C_DIM;
}

static int parse_state(const char *s) {
    if (!s) return ST_NONE;
    if (!strcmp(s, "ok")) return ST_OK;
    if (!strcmp(s, "warn")) return ST_WARN;
    if (!strcmp(s, "crit")) return ST_CRIT;
    if (!strcmp(s, "idle")) return ST_IDLE;
    return ST_UNKNOWN;
}

static inline void blend(Canvas *c, int x, int y, uint32_t col, int a) {
    if (x < 0 || y < 0 || x >= c->w || y >= c->h || a <= 0) return;
    uint32_t *p = &c->px[y * c->stride + x];
    if (a >= 255) { *p = col; return; }
    uint32_t d = *p;
    int r = ((col >> 16 & 255) * a + (d >> 16 & 255) * (255 - a)) / 255;
    int g = ((col >> 8 & 255) * a + (d >> 8 & 255) * (255 - a)) / 255;
    int b = ((col & 255) * a + (d & 255) * (255 - a)) / 255;
    *p = r << 16 | g << 8 | b;
}

static void fill(Canvas *c, int x, int y, int w, int h, uint32_t col) {
    if (x < 0) { w += x; x = 0; }
    if (y < 0) { h += y; y = 0; }
    if (x + w > c->w) w = c->w - x;
    if (y + h > c->h) h = c->h - y;
    for (int j = 0; j < h; j++)
        for (int i = 0; i < w; i++) c->px[(y + j) * c->stride + x + i] = col;
}

/* Rounded rectangle with antialiased corners. */
static void rrect(Canvas *c, int x, int y, int w, int h, int r, uint32_t col) {
    if (r * 2 > h) r = h / 2;
    if (r * 2 > w) r = w / 2;
    fill(c, x, y + r, w, h - 2 * r, col);
    fill(c, x + r, y, w - 2 * r, r, col);
    fill(c, x + r, y + h - r, w - 2 * r, r, col);
    for (int j = 0; j < r; j++)
        for (int i = 0; i < r; i++) {
            float dx = r - i - 0.5f, dy = r - j - 0.5f;
            float a = r + 0.5f - sqrtf(dx * dx + dy * dy);
            int al = a >= 1 ? 255 : a <= 0 ? 0 : (int)(a * 255);
            blend(c, x + i, y + j, col, al);
            blend(c, x + w - 1 - i, y + j, col, al);
            blend(c, x + i, y + h - 1 - j, col, al);
            blend(c, x + w - 1 - i, y + h - 1 - j, col, al);
        }
}

static void disc(Canvas *c, int cx, int cy, int r, uint32_t col) { rrect(c, cx - r, cy - r, 2 * r, 2 * r, r, col); }

/* Rectangle with its top-left and bottom-right corners cut off by k. */
static void chamfer(Canvas *c, int x, int y, int w, int h, int k, uint32_t col) {
    if (k * 2 > h) k = h / 2;
    if (k * 2 > w) k = w / 2;
    for (int j = 0; j < h; j++) {
        int l = j < k ? k - j : 0, r = j >= h - k ? j - (h - k) + 1 : 0;
        fill(c, x + l, y + j, w - l - r, 1, col);
    }
}

/* A card or button surface: rounded, or in cyber themes chamfered with an
 * outline in edge (none when edge is 0, e.g. filled buttons). */
static void panel(Canvas *c, int x, int y, int w, int h, int r, uint32_t col, uint32_t edge) {
    if (!th->cyber) { rrect(c, x, y, w, h, r, col); return; }
    int t = r / 6 > 2 ? r / 6 : 2, k = r * 3 / 2;
    if (edge) {
        chamfer(c, x, y, w, h, k, edge);
        chamfer(c, x + t, y + t, w - 2 * t, h - 2 * t, k - t / 2, col);
    } else chamfer(c, x, y, w, h, k, col);
}

/* Thick antialiased line segment (distance-to-segment coverage). */
static void seg(Canvas *c, float x0, float y0, float x1, float y1, float t, uint32_t col) {
    int minx = floorf(fminf(x0, x1) - t), maxx = ceilf(fmaxf(x0, x1) + t);
    int miny = floorf(fminf(y0, y1) - t), maxy = ceilf(fmaxf(y0, y1) + t);
    float dx = x1 - x0, dy = y1 - y0, l2 = dx * dx + dy * dy;
    for (int y = miny; y <= maxy; y++)
        for (int x = minx; x <= maxx; x++) {
            float px = x + 0.5f - x0, py = y + 0.5f - y0;
            float u = l2 > 0 ? (px * dx + py * dy) / l2 : 0;
            u = u < 0 ? 0 : u > 1 ? 1 : u;
            float ex = px - u * dx, ey = py - u * dy;
            float a = t / 2 + 0.5f - sqrtf(ex * ex + ey * ey);
            if (a > 0) blend(c, x, y, col, a >= 1 ? 255 : (int)(a * 255));
        }
}

/* ---------------------------------------------------------------- icons */

/* Icons are shapes, like the clock's digits: no icon font, and every one is
 * drawn in a single color (plus the surface it sits on, bg, to cut holes)
 * inside an s x s box at (x, y). Coordinates below are fractions of s. A
 * frame names them ("icon": "rain"); a name the renderer doesn't know draws
 * nothing and takes no room, so frontends can't break a device. */
static void fdisc(Canvas *c, float cx, float cy, float r, uint32_t col) {
    for (int y = (int)floorf(cy - r - 1); y <= (int)ceilf(cy + r + 1); y++)
        for (int x = (int)floorf(cx - r - 1); x <= (int)ceilf(cx + r + 1); x++) {
            float dx = x + 0.5f - cx, dy = y + 0.5f - cy, a = r + 0.5f - sqrtf(dx * dx + dy * dy);
            blend(c, x, y, col, a >= 1 ? 255 : a <= 0 ? 0 : (int)(a * 255));
        }
}

/* Convex polygon, antialiased by distance to its nearest edge. */
static void cpoly(Canvas *c, const float *p, int n, uint32_t col) {
    float x0 = p[0], x1 = p[0], y0 = p[1], y1 = p[1], area = 0;
    for (int i = 0; i < n; i++) {
        x0 = fminf(x0, p[2 * i]), x1 = fmaxf(x1, p[2 * i]);
        y0 = fminf(y0, p[2 * i + 1]), y1 = fmaxf(y1, p[2 * i + 1]);
        int k = (i + 1) % n;
        area += p[2 * i] * p[2 * k + 1] - p[2 * k] * p[2 * i + 1];
    }
    float sg = area < 0 ? -1 : 1;
    for (int y = (int)floorf(y0) - 1; y <= (int)ceilf(y1); y++)
        for (int x = (int)floorf(x0) - 1; x <= (int)ceilf(x1); x++) {
            float d = 1e9f;
            for (int i = 0; i < n; i++) {
                int k = (i + 1) % n;
                float ex = p[2 * k] - p[2 * i], ey = p[2 * k + 1] - p[2 * i + 1], l = sqrtf(ex * ex + ey * ey);
                if (l <= 0) continue;
                float e = sg * (ex * (y + 0.5f - p[2 * i + 1]) - ey * (x + 0.5f - p[2 * i])) / l;
                d = fminf(d, e);
            }
            float a = d + 0.5f;
            blend(c, x, y, col, a >= 1 ? 255 : a <= 0 ? 0 : (int)(a * 255));
        }
}

/* Unit-box helpers: X(f), Y(f) and S(f) scale fractions of the box. */
typedef struct { Canvas *c; float x, y, s, t; uint32_t col, bg; } Ic;
#define X(f) (k->x + (f) * k->s)
#define Y(f) (k->y + (f) * k->s)
#define S(f) ((f) * k->s)
static void i_line(Ic *k, float a, float b, float c2, float d) { seg(k->c, X(a), Y(b), X(c2), Y(d), k->t, k->col); }
static void i_dot(Ic *k, float a, float b, float r, uint32_t col) { fdisc(k->c, X(a), Y(b), S(r), col); }
static void i_box(Ic *k, float a, float b, float c2, float d, float r, uint32_t col) {
    rrect(k->c, (int)roundf(X(a)), (int)roundf(Y(b)), (int)roundf(S(c2 - a)), (int)roundf(S(d - b)), (int)roundf(S(r)), col);
}
static void i_tri(Ic *k, float a, float b, float c2, float d, float e, float f, uint32_t col) {
    float p[6] = {X(a), Y(b), X(c2), Y(d), X(e), Y(f)};
    cpoly(k->c, p, 3, col);
}
/* Arc from angle a0 to a1 (degrees, counterclockwise, 0 = right). */
static void i_arc(Ic *k, float cx, float cy, float r, float a0, float a1) {
    int n = 16;
    for (int i = 0; i < n; i++) {
        float u = (a0 + (a1 - a0) * i / n) * (float)M_PI / 180, v = (a0 + (a1 - a0) * (i + 1) / n) * (float)M_PI / 180;
        seg(k->c, X(cx + r * cosf(u)), Y(cy - r * sinf(u)), X(cx + r * cosf(v)), Y(cy - r * sinf(v)), k->t, k->col);
    }
}
static void i_sun(Ic *k, float cx, float cy, float r) {
    i_dot(k, cx, cy, r, k->col);
    for (int i = 0; i < 8; i++) {
        float a = i * (float)M_PI / 4;
        i_line(k, cx + r * 1.5f * cosf(a), cy + r * 1.5f * sinf(a), cx + r * 2.1f * cosf(a), cy + r * 2.1f * sinf(a));
    }
}
static void i_moon(Ic *k, float cx, float cy, float r) {
    i_dot(k, cx, cy, r, k->col);
    i_dot(k, cx + r * 0.45f, cy - r * 0.35f, r * 0.8f, k->bg);
}
/* A cloud scaled by z about (ox, oy), grown by g (to cut it out of what is behind). */
static void i_cloud(Ic *k, float ox, float oy, float z, float g, uint32_t col) {
    i_dot(k, ox + 0.30f * z, oy + 0.58f * z, 0.16f * z + g, col);
    i_dot(k, ox + 0.52f * z, oy + 0.44f * z, 0.22f * z + g, col);
    i_dot(k, ox + 0.74f * z, oy + 0.58f * z, 0.15f * z + g, col);
    i_box(k, ox + 0.14f * z - g, oy + 0.50f * z - g, ox + 0.89f * z + g, oy + 0.74f * z + g, 0.12f * z + g, col);
}
static void i_wet(Ic *k, int kind) { /* 0 rain, 1 drizzle, 2 snow, 3 sleet */
    i_cloud(k, 0, -0.14f, 1, 0, k->col);
    for (int i = 0; i < 3; i++) {
        float x = 0.32f + 0.2f * i;
        int flake = kind == 2 || (kind == 3 && i % 2);
        if (flake) i_dot(k, x, 0.78f, 0.06f, k->col), i_dot(k, x - 0.1f, 0.93f, 0.05f, k->col);
        else if (kind == 1) i_line(k, x, 0.76f, x - 0.03f, 0.84f);
        else i_line(k, x, 0.72f, x - 0.07f, 0.92f);
    }
}

static const char *const icon_names[] = {
    "sun", "moon", "partly", "partly-night", "cloud", "fog", "drizzle", "rain", "snow", "sleet", "storm",
    "wind", "drop", "umbrella", "sunrise", "sunset", "thermo", "bolt", "alert", "chip", "gpu", "memory",
    "disk", "server", "chat", "pulse", "gauge", "battery", "clock", "sliders", "power"};
enum { NICONS = sizeof icon_names / sizeof *icon_names };
static int icon_id(const char *name) {
    for (int i = 0; name && i < NICONS; i++)
        if (!strcmp(icon_names[i], name)) return i;
    return -1;
}

/* Draws the named icon; returns 0, drawing nothing, for an unknown name. */
static int icon(Canvas *c, const char *name, int x, int y, int s, uint32_t col, uint32_t bg) {
    int id = icon_id(name);
    if (id < 0 || s < 4) return 0;
#ifdef ODM_TRACE /* for scripts/check_theme.py: size and contrast of icons */
    fprintf(stderr, "icon\t%s\t%d\t%06x\t%06x\n", name, s, col, bg);
#endif
    Ic kk = {c, (float)x, (float)y, (float)s, fmaxf(s * 0.085f, 2), col, bg}, *k = &kk;
    switch (id) {
    case 0: i_sun(k, 0.5f, 0.5f, 0.2f); break;
    case 1: i_moon(k, 0.5f, 0.5f, 0.36f); break;
    case 2: case 3:
        if (id == 2) i_sun(k, 0.36f, 0.34f, 0.14f); else i_moon(k, 0.38f, 0.34f, 0.24f);
        i_cloud(k, 0.18f, 0.2f, 0.82f, k->t / k->s * 1.2f, bg);
        i_cloud(k, 0.18f, 0.2f, 0.82f, 0, col);
        break;
    case 4: i_cloud(k, 0, 0.02f, 1, 0, col); break;
    case 5:
        for (int i = 0; i < 4; i++) i_line(k, i % 2 ? 0.24f : 0.1f, 0.26f + 0.16f * i, i % 2 ? 0.9f : 0.76f, 0.26f + 0.16f * i);
        break;
    case 6: i_wet(k, 1); break;
    case 7: i_wet(k, 0); break;
    case 8: i_wet(k, 2); break;
    case 9: i_wet(k, 3); break;
    case 10:
        i_cloud(k, 0, -0.14f, 1, 0, col);
        i_tri(k, 0.56f, 0.6f, 0.36f, 0.82f, 0.54f, 0.82f, col);
        i_tri(k, 0.46f, 0.76f, 0.64f, 0.76f, 0.42f, 1.0f, col);
        break;
    case 11:
        i_line(k, 0.08f, 0.38f, 0.66f, 0.38f), i_arc(k, 0.66f, 0.27f, 0.11f, -90, 160);
        i_line(k, 0.08f, 0.56f, 0.86f, 0.56f);
        i_line(k, 0.08f, 0.74f, 0.56f, 0.74f), i_arc(k, 0.56f, 0.85f, 0.11f, 90, -160);
        break;
    case 12:
        i_dot(k, 0.5f, 0.64f, 0.25f, col);
        i_tri(k, 0.5f, 0.08f, 0.28f, 0.56f, 0.72f, 0.56f, col);
        break;
    case 13:
        i_dot(k, 0.5f, 0.5f, 0.42f, col);
        i_box(k, 0, 0.5f, 1, 1, 0, bg);
        i_line(k, 0.5f, 0.5f, 0.5f, 0.82f), i_arc(k, 0.41f, 0.82f, 0.09f, 0, -180);
        break;
    case 14: case 15:
        i_sun(k, 0.5f, 0.68f, 0.17f);
        i_box(k, 0, 0.68f, 1, 1, 0, bg);
        i_line(k, 0.06f, 0.68f, 0.94f, 0.68f);
        if (id == 14) i_line(k, 0.38f, 0.95f, 0.5f, 0.83f), i_line(k, 0.5f, 0.83f, 0.62f, 0.95f);
        else i_line(k, 0.38f, 0.83f, 0.5f, 0.95f), i_line(k, 0.5f, 0.95f, 0.62f, 0.83f);
        break;
    case 16:
        i_box(k, 0.39f, 0.06f, 0.61f, 0.7f, 0.11f, col);
        i_box(k, 0.45f, 0.13f, 0.55f, 0.5f, 0.05f, bg);
        i_dot(k, 0.5f, 0.76f, 0.19f, col);
        break;
    case 17:
        i_tri(k, 0.64f, 0.04f, 0.26f, 0.56f, 0.54f, 0.56f, col);
        i_tri(k, 0.46f, 0.44f, 0.74f, 0.44f, 0.36f, 0.96f, col);
        break;
    case 18:
        i_tri(k, 0.5f, 0.06f, 0.04f, 0.92f, 0.96f, 0.92f, col);
        i_tri(k, 0.5f, 0.27f, 0.2f, 0.82f, 0.8f, 0.82f, bg);
        i_line(k, 0.5f, 0.43f, 0.5f, 0.62f), i_dot(k, 0.5f, 0.73f, 0.055f, col);
        break;
    case 19:
        for (int i = 0; i < 3; i++) {
            float p = 0.32f + 0.18f * i;
            i_line(k, p, 0.06f, p, 0.94f), i_line(k, 0.06f, p, 0.94f, p);
        }
        i_box(k, 0.2f, 0.2f, 0.8f, 0.8f, 0.08f, col);
        i_box(k, 0.3f, 0.3f, 0.7f, 0.7f, 0.04f, bg);
        i_box(k, 0.4f, 0.4f, 0.6f, 0.6f, 0.02f, col);
        break;
    case 20:
        i_box(k, 0.04f, 0.2f, 0.96f, 0.72f, 0.06f, col);
        i_box(k, 0.04f + k->t / k->s, 0.2f + k->t / k->s, 0.96f - k->t / k->s, 0.72f - k->t / k->s, 0.03f, bg);
        i_dot(k, 0.36f, 0.46f, 0.17f, col), i_dot(k, 0.36f, 0.46f, 0.07f, bg);
        i_box(k, 0.62f, 0.34f, 0.82f, 0.58f, 0.02f, col);
        i_box(k, 0.2f, 0.72f, 0.7f, 0.84f, 0, col);
        break;
    case 21:
        i_box(k, 0.04f, 0.26f, 0.96f, 0.66f, 0.05f, col);
        for (int i = 0; i < 3; i++) i_box(k, 0.13f + 0.28f * i, 0.34f, 0.31f + 0.28f * i, 0.58f, 0.02f, bg);
        for (int i = 0; i < 8; i++) i_box(k, 0.1f + 0.11f * i, 0.66f, 0.15f + 0.11f * i, 0.8f, 0, col);
        break;
    case 22: case 23: {
        int n = id == 22 ? 1 : 3;
        float h = 0.84f / n;
        for (int i = 0; i < n; i++) {
            float y0 = 0.08f + h * i, y1 = y0 + h - (n > 1 ? 0.06f : 0);
            i_box(k, 0.1f, y0, 0.9f, y1, n > 1 ? 0.05f : 0.12f, col);
            i_dot(k, 0.74f, (y0 + y1) / 2, n > 1 ? 0.06f : 0.1f, bg);
            if (n == 1) i_box(k, 0.1f, 0.62f, 0.9f, 0.62f + k->t / k->s * 0.7f, 0, bg);
            else i_box(k, 0.2f, (y0 + y1) / 2 - 0.025f, 0.56f, (y0 + y1) / 2 + 0.025f, 0, bg);
        }
        break;
    }
    case 24:
        i_box(k, 0.06f, 0.12f, 0.94f, 0.7f, 0.16f, col);
        i_tri(k, 0.22f, 0.62f, 0.48f, 0.62f, 0.2f, 0.92f, col);
        for (int i = 0; i < 3; i++) i_dot(k, 0.3f + 0.2f * i, 0.41f, 0.07f, bg);
        break;
    case 25: {
        static const float pt[] = {0.04f, 0.56f, 0.28f, 0.56f, 0.4f, 0.2f, 0.58f, 0.86f, 0.7f, 0.56f, 0.96f, 0.56f};
        for (int i = 0; i < 5; i++) i_line(k, pt[2 * i], pt[2 * i + 1], pt[2 * i + 2], pt[2 * i + 3]);
        break;
    }
    case 26:
        i_arc(k, 0.5f, 0.66f, 0.42f, 180, 0);
        i_line(k, 0.5f, 0.66f, 0.5f + 0.3f * cosf(0.9f), 0.66f - 0.3f * sinf(0.9f));
        i_dot(k, 0.5f, 0.66f, 0.08f, col);
        break;
    case 27: {
        float q = k->t / k->s;
        i_box(k, 0.04f, 0.26f, 0.86f, 0.74f, 0.08f, col);
        i_box(k, 0.04f + q, 0.26f + q, 0.86f - q, 0.74f - q, 0.04f, bg);
        i_box(k, 0.04f + 2 * q, 0.26f + 2 * q, 0.6f, 0.74f - 2 * q, 0.02f, col);
        i_box(k, 0.86f, 0.4f, 0.96f, 0.6f, 0.02f, col);
        break;
    }
    case 28:
        i_arc(k, 0.5f, 0.5f, 0.42f, 0, 360);
        i_line(k, 0.5f, 0.5f, 0.5f, 0.24f), i_line(k, 0.5f, 0.5f, 0.7f, 0.5f);
        break;
    case 29:
        for (int i = 0; i < 3; i++) {
            float y = 0.22f + 0.28f * i, kx = i == 1 ? 0.32f : i ? 0.56f : 0.68f;
            i_line(k, 0.08f, y, 0.92f, y), i_dot(k, kx, y, 0.11f, col);
        }
        break;
    case 30:
        i_arc(k, 0.5f, 0.54f, 0.36f, 60, -240);
        i_line(k, 0.5f, 0.06f, 0.5f, 0.46f);
        break;
    }
    return 1;
}
#undef X
#undef Y
#undef S

/* ---------------------------------------------------------------- text */

typedef struct { stbtt_fontinfo info; unsigned char *data; } Font;
static Font font_regular, font_bold;

/* Type sizes in font pixels. ty_T is the smallest readable size, from the
 * device's minimum cap height (--min-cap); no text is fitted below it. The
 * dashboard draws labels at ty_L, medium text at ty_M and values at ty_V,
 * which grow above ty_T while everything still fits on one screen. */
static int g_cap, ty_T = 12, ty_L, ty_M, ty_V;
static void set_type(int scale10) { ty_L = ty_T * scale10 / 10; ty_M = ty_L * 115 / 100; ty_V = ty_L * 3 / 2; }

static void load_font(Font *f, const char *path) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    struct stat st;
    if (fd < 0 || fstat(fd, &st)) die(path);
    f->data = mmap(NULL, st.st_size, PROT_READ, MAP_PRIVATE, fd, 0);
    close(fd);
    if (f->data == MAP_FAILED || !stbtt_InitFont(&f->info, f->data, stbtt_GetFontOffsetForIndex(f->data, 0))) {
        errno = 0;
        die(path);
    }
}

/* Glyph cache: rasterising is the only costly part of a redraw. */
typedef struct { Font *f; int cp, px, w, h, xoff, yoff; unsigned char *bmp; } Glyph;
#define GCACHE 1024
static Glyph gcache[GCACHE];

static Glyph *glyph(Font *f, int cp, int px) {
    unsigned hsh = ((unsigned)cp * 2654435761u ^ (unsigned)px * 40503u ^ (f == &font_bold)) % GCACHE;
    Glyph *g = &gcache[hsh];
    if (g->bmp && g->f == f && g->cp == cp && g->px == px) return g;
    free(g->bmp);
    float s = stbtt_ScaleForPixelHeight(&f->info, px);
    g->f = f; g->cp = cp; g->px = px;
    g->bmp = stbtt_GetCodepointBitmap(&f->info, s, s, cp, &g->w, &g->h, &g->xoff, &g->yoff);
    if (!g->bmp) g->bmp = calloc(1, 1), g->w = g->h = 0;
    return g;
}

static int utf8_next(const char **s) {
    const unsigned char *p = (const unsigned char *)*s;
    int cp, n;
    if (p[0] < 0x80) cp = p[0], n = 1;
    else if ((p[0] & 0xE0) == 0xC0 && p[1]) cp = (p[0] & 31) << 6 | (p[1] & 63), n = 2;
    else if ((p[0] & 0xF0) == 0xE0 && p[1] && p[2]) cp = (p[0] & 15) << 12 | (p[1] & 63) << 6 | (p[2] & 63), n = 3;
    else if ((p[0] & 0xF8) == 0xF0 && p[1] && p[2] && p[3]) cp = (p[0] & 7) << 18 | (p[1] & 63) << 12 | (p[2] & 63) << 6 | (p[3] & 63), n = 4;
    else cp = '?', n = 1;
    *s += n;
    return cp;
}

static int text_width(Font *f, const char *s, int px) {
    float sc = stbtt_ScaleForPixelHeight(&f->info, px), w = 0;
    int prev = 0;
    while (*s) {
        int cp = utf8_next(&s), adv, lsb;
        if (prev) w += sc * stbtt_GetCodepointKernAdvance(&f->info, prev, cp);
        stbtt_GetCodepointHMetrics(&f->info, cp, &adv, &lsb);
        w += sc * adv;
        prev = cp;
    }
    return (int)ceilf(w);
}

/* Ascent in pixels, so callers can align on a baseline. */
static int ascent(Font *f, int px) {
    int a, d, g;
    stbtt_GetFontVMetrics(&f->info, &a, &d, &g);
    return (int)roundf(a * stbtt_ScaleForPixelHeight(&f->info, px));
}

/* Draws s with its baseline at y. Returns the width drawn. */
static int text(Canvas *c, Font *f, int x, int y, const char *s, int px, uint32_t col) {
    float sc = stbtt_ScaleForPixelHeight(&f->info, px), pen = x;
    int prev = 0;
#ifdef ODM_TRACE /* host builds for scripts/check_theme.py: one line per text run */
    int bx = x + 1, by = y - px / 4;
    uint32_t bg = bx >= 0 && by >= 0 && bx < c->w && by < c->h ? c->px[by * c->stride + bx] & 0xffffff : 0;
    fprintf(stderr, "text\t%s\t%d\t%06x\t%06x\t%s\n", f == &font_bold ? "bold" : "regular", px, col, bg, s);
#endif
    while (*s) {
        int cp = utf8_next(&s), adv, lsb;
        if (prev) pen += sc * stbtt_GetCodepointKernAdvance(&f->info, prev, cp);
        Glyph *g = glyph(f, cp, px);
        int gx = (int)roundf(pen) + g->xoff, gy = y + g->yoff;
        for (int j = 0; j < g->h; j++)
            for (int i = 0; i < g->w; i++) blend(c, gx + i, gy + j, col, g->bmp[j * g->w + i]);
        stbtt_GetCodepointHMetrics(&f->info, cp, &adv, &lsb);
        pen += sc * adv;
        prev = cp;
    }
    return (int)roundf(pen) - x;
}

/* Largest size <= px at which s fits in maxw. Shrinking stops at ty_T before
 * going below it, so text only gets unreadable when even ty_T can't fit. */
static int fit(Font *f, const char *s, int px, int maxw) {
    while (px > 12 && text_width(f, s, px) > maxw) {
        int n = px * 9 / 10;
        px = px > ty_T && n < ty_T ? ty_T : n;
    }
    return px;
}

/* Font pixel size whose capital letters are cap pixels tall, in both fonts. */
static float cap_ratio(Font *f) {
    int a, d, g, x0, y0, x1, y1;
    stbtt_GetFontVMetrics(&f->info, &a, &d, &g);
    if (!stbtt_GetCodepointBox(&f->info, 'H', &x0, &y0, &x1, &y1) || y1 <= 0) return 0.7f;
    return (float)y1 / (a - d);
}
static void type_init(int screen_h) {
    int cap = g_cap > 0 ? g_cap : screen_h * 23 / 1000;
    int r = (int)ceilf(cap / cap_ratio(&font_regular)), b = (int)ceilf(cap / cap_ratio(&font_bold));
    ty_T = r > b ? r : b;
    set_type(10);
}

static void fmt_num(double v, char *out, size_t len) {
    double a = fabs(v);
    if (a == floor(a) && a < 1e9) snprintf(out, len, "%.0f", v);
    else snprintf(out, len, a >= 100 ? "%.0f" : a >= 10 ? "%.1f" : "%.2f", v);
}

/* Widget value as text: numbers formatted, strings as-is, null as "-". */
static const char *value_text(J *w, const char *key, char *buf, size_t len) {
    J *v = jget(w, key);
    if (v && v->type == J_NUM) { fmt_num(v->num, buf, len); return buf; }
    if (v && v->type == J_STR) return v->str;
    return "-";
}

/* --------------------------------------------------------------- widgets */

typedef struct { int x, y, w, h; } Box;

/* "31.9 / 34.2 GB" for a bar. */
static void bar_line(J *w, char *line, size_t len) {
    char nb[64], mb[32];
    const char *unit = jstr(w, "unit", NULL);
    fmt_num(jnum(w, "max", 0), mb, sizeof mb);
    snprintf(line, len, "%s / %s%s%s", value_text(w, "value", nb, sizeof nb), mb, unit ? " " : "", unit ? unit : "");
}

/* "97 %" for a sparkline: its last numeric value. */
static void spark_line(J *w, char *line, size_t len) {
    J *vals = jget(w, "values");
    const char *unit = jstr(w, "unit", NULL);
    double last = NAN;
    char nb[64];
    for (J *k = vals ? vals->kid : NULL; k; k = k->next)
        if (k->type == J_NUM) last = k->num;
    if (last == last) fmt_num(last, nb, sizeof nb); else strcpy(nb, "-");
    snprintf(line, len, "%s%s%s", nb, unit && last == last ? " " : "", unit && last == last ? unit : "");
}

/* Card geometry at the current type sizes. */
#define PAD (ty_L / 3)
#define LGAP (ty_L / 4)
#define ACC (ty_L / 8 + 2) /* width of the state band on the left edge */

/* An icon sits in front of a widget's main line (the value; a sparkline's
 * label), a little taller than that line's capitals, and centred on them. */
static int icon_size(Font *f, int px) { return ascent(f, px) * 6 / 5; }
/* Icons are extra: they never shape the layout or shrink text. icon_room is
 * the room one takes beside text s (font tf, wanted size tpx) in avail
 * pixels, or 0 when the text would no longer fit at the size it gets alone. */
static int icon_room(J *w, Font *f, int px, Font *tf, const char *s, int tpx, int avail) {
    int r = icon_id(jstr(w, "icon", NULL)) < 0 ? 0 : icon_size(f, px) * 5 / 4;
    return r && fit(tf, s, tpx, avail - r) == fit(tf, s, tpx, avail) ? r : 0;
}
static int icon_at(Canvas *c, J *w, int room, int x, int base, Font *f, int px, uint32_t col, uint32_t bg) {
    int s = icon_size(f, px), cap = ascent(f, px);
    return room && icon(c, jstr(w, "icon", NULL), x, base - cap / 2 - s / 2, s, col, bg) ? room : 0;
}

/* Inner width a widget needs to show everything at ty_T. */
static int need_width(J *w) {
    const char *type = jstr(w, "type", ""), *unit = jstr(w, "unit", NULL), *detail = jstr(w, "detail", NULL);
    char nb[64], line[160];
    int T = ty_T, n = 0, lw = text_width(&font_regular, jstr(w, "label", ""), T);
    if (!strcmp(type, "value") || !strcmp(type, "text")) {
        n = text_width(&font_bold, value_text(w, "value", nb, sizeof nb), T);
        if (unit) n += T / 3 + text_width(&font_regular, unit, T);
    } else if (!strcmp(type, "bar")) {
        bar_line(w, line, sizeof line);
        n = text_width(&font_bold, line, T);
    } else if (!strcmp(type, "sparkline")) {
        spark_line(w, line, sizeof line);
        lw += T / 2 + text_width(&font_bold, line, T);
    } else if (!strcmp(type, "key")) {
        return text_width(&font_bold, value_text(w, "value", nb, sizeof nb), T); /* the label is optional */
    } else if (!strcmp(type, "status")) {
        n = T * 3 / 4 + text_width(&font_bold, value_text(w, "value", nb, sizeof nb), T);
        if (detail) { int d = T * 3 / 4 + text_width(&font_regular, detail, T); if (d > n) n = d; }
    }
    return n > lw ? n : lw;
}

/* Card height a widget needs at the current type sizes. */
static int card_height(J *w) {
    const char *type = jstr(w, "type", "");
    if (!strcmp(type, "key")) return 2 * PAD + (int)(ty_L * cap_ratio(&font_bold)) + ty_L / 4;
    int h = PAD + ascent(&font_regular, ty_L) + LGAP + PAD;
    if (!strcmp(type, "value")) h += ascent(&font_bold, ty_V);
    else if (!strcmp(type, "text")) h += ascent(&font_bold, ty_M) + ty_M / 5;
    else if (!strcmp(type, "bar")) h += ascent(&font_bold, ty_M) + LGAP + ty_L / 4;
    else if (!strcmp(type, "sparkline")) h += ty_L * 6 / 5;
    else if (!strcmp(type, "status"))
        h += ascent(&font_bold, ty_M) + (jstr(w, "detail", NULL) ? LGAP + ascent(&font_regular, ty_L) + ty_L / 5 : 0);
    else h += ascent(&font_regular, ty_L);
    return h;
}
static int section_height(void) { return ty_L * 16 / 10; }

static void draw_section(Canvas *c, J *w, Box b) {
    int st = parse_state(jstr(w, "state", NULL));
    char nb[32];
    const char *label = jstr(w, "label", ""), *val = value_text(w, "value", nb, sizeof nb);
    const char *detail = jstr(w, "detail", NULL);
    int px = ty_L, base = b.y + b.h / 2 + ascent(&font_bold, px) / 2 - px / 10;
    int r = px / 4, x = b.x + r, end = b.x + b.w;
    uint32_t fg = C_TEXT, sc = state_color(st), lab = C_DIM;
    if (th->mono && st == ST_CRIT) { /* inverted strip: no hue to tell crit apart */
        rrect(c, b.x, b.y + 2, b.w, b.h - 6, px / 4, C_TEXT);
        fg = sc = lab = C_BG;
        x += r;
    }
    disc(c, x, base - px * 35 / 100, r, sc);
    x += r * 3;
    x += icon_at(c, w, icon_room(w, &font_bold, px, &font_bold, label, px, b.x + b.w - x - px * 4), x, base, &font_bold, px,
                 fg == C_TEXT ? C_ACCENT : fg, th->mono && st == ST_CRIT ? C_TEXT : C_BG);
    x += text(c, &font_bold, x, base, label, px, fg) + px / 2;
    x += text(c, &font_regular, x, base, val, fit(&font_regular, val, px, end - x), sc) + px / 2;
    if (detail && x + text_width(&font_regular, detail, ty_T) <= end)
        text(c, &font_regular, x, base, detail, fit(&font_regular, detail, px, end - x), lab);
    fill(c, b.x, b.y + b.h - 2, b.w, 2, C_EDGE);
}

static void draw_widget(Canvas *c, J *w, Box b) {
    const char *type = jstr(w, "type", ""), *label = jstr(w, "label", "");
    const char *unit = jstr(w, "unit", NULL);
    int st = parse_state(jstr(w, "state", NULL));
    uint32_t sc = state_color(st);
    char nb[64], line[160];
    int L = ty_L, M = ty_M, pad = PAD, acc = ACC;

    /* fg, lab and track replace C_TEXT, C_DIM and C_LINE inside the card. */
    uint32_t card = C_CARD, fg = C_TEXT, lab = C_DIM, track = C_LINE;
    if (th->mono && st == ST_CRIT) card = C_TEXT, fg = lab = sc = C_BG, track = C_DIM;
    panel(c, b.x, b.y, b.w, b.h, L / 4, card, st == ST_WARN || st == ST_CRIT ? sc : C_EDGE);
    if (th->mono && st == ST_WARN) rrect(c, b.x, b.y, acc * 2, b.h, acc / 2, sc);
    else if (st != ST_NONE) rrect(c, b.x, b.y + b.h / 6, acc, b.h * 2 / 3, acc / 2, sc);

    int ix = b.x + pad + acc, iw = b.w - 2 * pad - acc;
    int ly = b.y + pad + ascent(&font_regular, L);
    uint32_t vcol = st == ST_WARN || st == ST_CRIT ? sc : st == ST_UNKNOWN ? lab : fg;
    /* Icons: the accent, unless the state tints the value. */
    uint32_t icol = vcol == fg && card == C_CARD ? C_ACCENT : vcol;
    int bottom = b.y + b.h - pad;

    /* key: one line, the value; the label beside it only when both fit. */
    if (!strcmp(type, "key")) {
        const char *v = value_text(w, "value", nb, sizeof nb);
        int base = b.y + (b.h + (int)(L * cap_ratio(&font_bold))) / 2;
        int vw = text_width(&font_bold, v, L), lw = *label ? text_width(&font_regular, label, L) : 0;
        if (lw && lw + L / 2 + vw <= iw) {
            text(c, &font_regular, ix, base, label, L, lab);
            text(c, &font_bold, ix + iw - vw, base, v, L, vcol);
        } else
            text(c, &font_bold, ix, base, v, fit(&font_bold, v, L, iw), vcol);
        return;
    }

    if (!strcmp(type, "sparkline")) {
        J *vals = jget(w, "values");
        /* Scale min..max; min defaults to 0, and without max the data's
         * largest value is the top. */
        double lo = jnum(w, "min", 0), max = jnum(w, "max", NAN), dmax = lo;
        int n = 0;
        for (J *k = vals ? vals->kid : NULL; k; k = k->next, n++)
            if (k->type == J_NUM) dmax = fmax(dmax, k->num);
        if (!(max > lo)) max = dmax;
        max -= lo;
        spark_line(w, line, sizeof line);
        int tpx = fit(&font_bold, line, M, iw / 2), tw = text_width(&font_bold, line, tpx);
        text(c, &font_bold, ix + iw - tw, ly, line, tpx, vcol);
        int io = icon_at(c, w, icon_room(w, &font_regular, L, &font_regular, label, L, iw - tw - L / 2), ix, ly,
                         &font_regular, L, icol, card);
        text(c, &font_regular, ix + io, ly, label, fit(&font_regular, label, L, iw - io - tw - L / 2), lab);
        int gy = ly + LGAP, gh = bottom - gy;
        fill(c, ix, bottom, iw, 2, track);
        if (n && max > 0) {
            float dx = n > 1 ? (float)iw / (n - 1) : 0, t = L / 18.0f + 2;
            /* cyber: a wide dim pass under the line, as a glow */
            for (int pass = th->cyber ? 0 : 1; pass < 2; pass++) {
                float px = -1, py = 0, tt = pass ? t : t * 3;
                uint32_t col = pass ? sc : SHADE(sc);
                int i = 0;
                for (J *k = vals->kid; k; k = k->next, i++) {
                    if (k->type != J_NUM) { px = -1; continue; }
                    float x = ix + (n > 1 ? i * dx : iw), y = bottom - gh * fminf(fmaxf((k->num - lo) / max, 0), 1);
                    if (px >= 0) seg(c, px, py, x, y, tt, col);
                    else disc(c, (int)x, (int)y, (int)(tt / 2) + 1, col);
                    px = x, py = y;
                }
            }
        }
        return;
    }
    /* An icon goes in front of the value where it fits beside it, else in
     * front of the label (status: always the label, beside the state dot's
     * word would read as one sign). */
    const char *v = !strcmp(type, "bar") ? (bar_line(w, line, sizeof line), line) : value_text(w, "value", nb, sizeof nb);
    int text_type = !strcmp(type, "text"), big = text_type ? M : ty_V, upx = L;
    int uw = unit && (text_type || !strcmp(type, "value")) ? text_width(&font_regular, unit, upx) + upx / 3 : 0;
    int vroom = 0;
    if (!strcmp(type, "value") || text_type) {
        vroom = icon_room(w, &font_bold, big, &font_bold, v, big, iw - uw);
        if (vroom && uw && text_width(&font_bold, v, big) + uw > iw - vroom) vroom = 0;
    } else if (!strcmp(type, "bar"))
        vroom = icon_room(w, &font_bold, M, &font_bold, line, M, iw), big = M;
    int lo = vroom ? 0 : icon_at(c, w, icon_room(w, &font_regular, L, &font_regular, label, L, iw), ix, ly,
                                 &font_regular, L, icol, card);
    text(c, &font_regular, ix + lo, ly, label, fit(&font_regular, label, L, iw - lo), lab);
    if (!strcmp(type, "value") || text_type) {
        int base = bottom - (text_type ? M / 5 : 0);
        int io = icon_at(c, w, vroom, ix, base, &font_bold, big, icol, card), vx = ix + io, vw = iw - io;
        int vpx = fit(&font_bold, v, big, vw - uw);
        if (unit && text_width(&font_bold, v, vpx) + uw > vw) uw = 0, unit = NULL;
        int x = vx + text(c, &font_bold, vx, base, v, vpx, vcol);
        if (unit) text(c, &font_regular, x + upx / 3, base, unit, fit(&font_regular, unit, upx, ix + iw - x - upx / 3), lab);
    } else if (!strcmp(type, "bar")) {
        J *jv = jget(w, "value");
        double max = jnum(w, "max", 0), val = jv && jv->type == J_NUM ? jv->num : NAN;
        int bh = L / 4, by = bottom - bh;
        int io = icon_at(c, w, vroom, ix, by - LGAP, &font_bold, M, icol, card);
        text(c, &font_bold, ix + io, by - LGAP, line, fit(&font_bold, line, M, iw - io), vcol);
        uint32_t on = st == ST_NONE ? fg : sc;
        double f = max > 0 && val == val ? fmin(fmax(val / max, 0), 1) : 0;
        if (th->cyber) { /* a meter of segments; any use lights the first */
            int nseg = iw / (bh * 2) > 4 ? iw / (bh * 2) : 4, sg = bh / 3 > 1 ? bh / 3 : 1;
            int lit = f > 0 ? (int)ceil(f * nseg) : 0;
            for (int i = 0; i < nseg; i++) {
                int x0 = ix + i * (iw + sg) / nseg, x1 = ix + (i + 1) * (iw + sg) / nseg - sg;
                fill(c, x0, by, x1 - x0, bh, i < lit ? on : track);
            }
        } else {
            rrect(c, ix, by, iw, bh, bh / 2, track);
            int fw = (int)(iw * f);
            if (fw > 0) rrect(c, ix, by, fw < bh ? bh : fw, bh, bh / 2, on);
        }
    } else if (!strcmp(type, "status")) {
        const char *detail = jstr(w, "detail", NULL);
        int base = bottom - (detail ? ty_L / 5 + ascent(&font_regular, L) + LGAP : 0);
        int vpx = fit(&font_bold, v, M, iw - ty_T * 3 / 4), r = vpx / 4;
        disc(c, ix + r, base - vpx * 35 / 100, r, sc);
        text(c, &font_bold, ix + r * 3, base, v, vpx, vcol);
        if (detail) text(c, &font_regular, ix + r * 3, bottom - L / 5, detail, fit(&font_regular, detail, L, iw - r * 3), lab);
    } else {
        text(c, &font_regular, ix, bottom, "unsupported widget", fit(&font_regular, "unsupported widget", L, iw), lab);
    }
}

/* -------------------------------------------------------------- screens */

static void dim(Canvas *c) {
#ifdef ODM_TRACE
    fprintf(stderr, "dim\n");
#endif
    for (int y = 0; y < c->h; y++)
        for (int x = 0; x < c->w; x++) {
            uint32_t *p = &c->px[y * c->stride + x];
            *p = SHADE(*p);
        }
}

static void center_msg(Canvas *c, const char *a, const char *b) {
    int px = c->w / 16 > ty_M ? c->w / 16 : ty_M;
    int pa = fit(&font_bold, a, px, c->w * 9 / 10), pb = b ? fit(&font_regular, b, ty_T, c->w * 9 / 10) : 0;
    text(c, &font_bold, (c->w - text_width(&font_bold, a, pa)) / 2, c->h / 2, a, pa, C_TEXT);
    if (b) text(c, &font_regular, (c->w - text_width(&font_regular, b, pb)) / 2, c->h / 2 + px * 3 / 2, b, pb, C_DIM);
}

static void fmt_age(long s, char *out, size_t len) {
    if (s < 120) snprintf(out, len, "%lds", s);
    else if (s < 7200) snprintf(out, len, "%ldm", s / 60);
    else snprintf(out, len, "%ldh", s / 3600);
}

/* Margins follow the short side, so landscape keeps portrait's spacing. */
static int marg(const Canvas *c) { return (c->w < c->h ? c->w : c->h) / 36; }
/* Every card has a status bar above its title row and a row of dots below. */
static int card_top(const Canvas *c) { return marg(c) / 2 + ty_T * 13 / 10; }

/* Titles as given; cyber themes set them in capitals (ASCII only). */
static void title_case(char *out, size_t len, const char *s) {
    snprintf(out, len, "%s", s);
    for (char *p = out; th->cyber && *p; p++)
        if (*p >= 'a' && *p <= 'z') *p -= 32;
}
static int foot_h(void) { return ty_T; }

/* Layout. Each widget keeps its span when its text fits there at ty_T and
 * otherwise takes the full width; the last widget in a row widens to fill it.
 * A full-width status starts a section. Rows that don't fit on one screen go
 * to further pages, breaking before a section where possible. */
enum { MAXW = 128 };
typedef struct {
    int nw, npages, cols, cw;
    J *item[MAXW];
    int row[MAXW], col[MAXW], span[MAXW];
    int sect[MAXW], rh[MAXW], ry[MAXW], page[MAXW]; /* per row */
} Layout;

static void layout(Canvas *c, J *root, Layout *o, int m, int gap, int top) {
    J *ws = jget(root, "widgets");
    int cols = (int)jnum(root, "cols", 1);
    cols = cols < 1 ? 1 : cols > 12 ? 12 : cols;
    int cw = (c->w - 2 * m - gap * (cols - 1)) / cols, nrows = 0, cur = cols;
    o->nw = 0; o->cols = cols; o->cw = cw;
    for (J *w = ws && ws->type == J_ARR ? ws->kid : NULL; w && o->nw < MAXW; w = w->next) {
        int s = (int)jnum(w, "span", 1), i = o->nw;
        s = s < 1 ? 1 : s > cols ? cols : s;
        int sect = s == cols && !strcmp(jstr(w, "type", ""), "status");
        if (!sect && s < cols && cw * s + gap * (s - 1) - 2 * PAD - ACC < need_width(w)) s = cols;
        if (cur + s > cols || sect || (nrows && o->sect[nrows - 1])) {
            if (i && cur < cols) o->span[i - 1] += cols - cur; /* widen the row's last widget */
            cur = 0; o->sect[nrows] = sect; o->rh[nrows] = 0; nrows++;
        }
        o->item[i] = w; o->row[i] = nrows - 1; o->col[i] = cur; o->span[i] = s;
        int h = sect ? section_height() : card_height(w);
        if (h > o->rh[nrows - 1]) o->rh[nrows - 1] = h;
        cur += s; o->nw++;
    }
    if (o->nw && cur < cols) o->span[o->nw - 1] += cols - cur;

    int avail = c->h - top - m - foot_h(), y = 0, page = 0;
    for (int r = 0; r < nrows; r++) {
        if (o->sect[r] && y) { /* keep a section together when it fits on a page */
            int gh = o->rh[r];
            for (int k = r + 1; k < nrows && !o->sect[k]; k++) gh += gap + o->rh[k];
            if (y + gh > avail && gh <= avail) page++, y = 0;
        }
        if (y && y + o->rh[r] > avail) page++, y = 0;
        o->page[r] = page; o->ry[r] = top + y;
        y += o->rh[r] + gap;
    }
    o->npages = page + 1;
}

/* Carousel: each frontend's pages (one deck per --url, in order), then the
 * device battery (when it has a fuel gauge), then the clock, then settings. A swipe moves one card and
 * wraps at the ends; a tap on the dots opens the overview grid, where a tap
 * jumps to any card. Nothing else moves it, so the card picked stays. */
enum { V_DASH, V_BAT, V_CLOCK, V_SET };
/* A deck: one frame laid out as pages, with what the dots and the overview
 * need about each page. */
typedef struct {
    int page, npages, worst[MAXW];
    char title[64], icon[16], sum[MAXW][96]; /* title, its icon, and the labels on each page */
} Deck;
enum { MAXSRC = 4 };
static Deck g_decks[MAXSRC], g_batdeck;
static int g_nsrc = 1, g_src; /* frontends, and the one shown in V_DASH */
static int g_view = V_DASH;
static time_t g_clock;
static int g_rot; /* see present() */
static char g_bar_title[96], g_bar_icon[16]; /* landscape: title (and icon) shown in the status bar */
static long g_bar_age = -2;  /* with it: -1 fresh dot, >= 0 stale age, -2 neither */
static int g_bar_noclock;    /* the clock card: no time and date in the bar */
static void draw_status(Canvas *c);
static void draw_dots(Canvas *c);

/* Tappable widgets on the card shown: a widget with "tap" sends that id back
 * to its frontend (docs/frame-protocol.md). Ids are [a-z0-9-] only. */
typedef struct { Box b; char id[32]; } Tap;
static Tap g_taps[MAXW];
static int g_ntap;
static void tap_add(Box b, const char *id) {
    if (g_ntap >= MAXW || !id || !*id || strlen(id) >= sizeof g_taps[0].id || strspn(id, "abcdefghijklmnopqrstuvwxyz0123456789-") != strlen(id)) return;
    g_taps[g_ntap].b = b;
    snprintf(g_taps[g_ntap++].id, sizeof g_taps[0].id, "%s", id);
}
static const char *tap_hit(int x, int y) {
    for (int i = 0; i < g_ntap; i++) {
        Box b = g_taps[i].b;
        if (x >= b.x && x < b.x + b.w && y >= b.y && y < b.y + b.h) return g_taps[i].id;
    }
    return NULL;
}

static int state_rank(int st) {
    return st == ST_CRIT ? 5 : st == ST_WARN ? 4 : st == ST_UNKNOWN ? 3 : st == ST_OK ? 2 : st == ST_IDLE ? 1 : 0;
}

/* Lay out and draw a frame into deck d: a frontend's (live, polled) or the
 * battery's. age < 0 means fresh; otherwise seconds since the last good
 * poll, and the card is marked stale. err explains why. With draw 0 it only
 * counts the pages and their worst states, for the dots and the overview. */
static void render(Canvas *c, Deck *d, const char *frame, long age, const char *err, int live, int draw) {
    if (draw) fill(c, 0, 0, c->w, c->h, C_BG), g_bar_title[0] = g_bar_icon[0] = 0, g_ntap = 0;
    set_type(10);
    J *root = frame && *frame ? jparse(frame) : NULL;
    const char *msg = !root ? (frame && *frame ? "Bad frame" : "Waiting for data")
                      : (int)jnum(root, "v", 0) != 1 ? "Unsupported frame version" : NULL;
    int *sel = &d->page, *np = &d->npages, *wst = d->worst;
    char (*sum)[96] = d->sum, *ctitle = d->title;
    if (msg) {
        *sel = 0, *np = 1, wst[0] = 0;
        ctitle[0] = d->icon[0] = 0;
        snprintf(sum[0], sizeof sum[0], "%s", msg);
        if (draw) { center_msg(c, msg, root ? NULL : err); draw_status(c); draw_dots(c); }
        return;
    }

    /* Bigger text first: the largest scale (up to 1.4x the minimum) at which
     * everything fits on one screen. If nothing fits even at the minimum,
     * page, using the largest scale that needs no more pages than that. */
    static Layout lo;
    /* Landscape is short: the title moves into the status bar. */
    int m = marg(c), gap = m * 2 / 3, hh = 0, want = 0, t0 = card_top(c), wide = c->w > c->h;
    for (int pass = 0; pass < 2; pass++)
        for (int s10 = pass ? 14 : 10; s10 >= 10; s10--) {
            set_type(s10);
            hh = wide ? 0 : ty_M * 17 / 10;
            layout(c, root, &lo, m, gap, t0 + hh + gap);
            if (!pass) { want = lo.npages; break; }
            if (lo.npages <= want) { pass = 2; break; }
        }
    int page = *sel, worst[MAXW] = {0};
    if (page >= lo.npages) page = lo.npages - 1;
    if (page < 0) page = 0;
    for (int i = 0; i < lo.nw; i++) {
        int pg = lo.page[lo.row[i]], st = parse_state(jstr(lo.item[i], "state", NULL));
        if (state_rank(st) > state_rank(worst[pg])) worst[pg] = st;
    }
    *sel = page; *np = lo.npages;
    memcpy(wst, worst, sizeof worst);
    title_case(ctitle, 64, jstr(root, "title", ""));
    snprintf(d->icon, sizeof d->icon, "%s", jstr(root, "icon", ""));
    for (int p = 0; p < lo.npages; p++) sum[p][0] = 0;
    for (int i = 0; i < lo.nw; i++) { /* each label once, in order */
        char *s = sum[lo.page[lo.row[i]]], pat[64], probe[104];
        const char *lab = jstr(lo.item[i], "label", "");
        size_t k = strlen(s);
        snprintf(pat, sizeof pat, ", %s,", lab);
        snprintf(probe, sizeof probe, ", %s,", s);
        if (!*lab || strstr(probe, pat) || k + strlen(lab) + 3 > sizeof sum[0]) continue;
        snprintf(s + k, sizeof sum[0] - k, "%s%s", k ? ", " : "", lab);
    }
    if (!draw) return;
#ifdef ODM_TRACE
    fprintf(stderr, "pages\t%d\tscale\t%d\n", lo.npages, ty_L * 100 / ty_T);
#endif

    int tpx = ty_M;
    char title[96];
    title_case(title, sizeof title, jstr(root, "title", ""));
    if (wide) {
        snprintf(g_bar_title, sizeof g_bar_title, "%s", title), g_bar_age = live ? age : -2;
        snprintf(g_bar_icon, sizeof g_bar_icon, "%s", d->icon);
    } else {
        int tb = t0 + (hh + ascent(&font_bold, tpx)) / 2 - tpx / 8, s = icon_size(&font_bold, tpx), io = 0;
        if (icon(c, d->icon, m, tb - ascent(&font_bold, tpx) / 2 - s / 2, s, C_ACCENT, C_BG)) io = s * 5 / 4;
        text(c, &font_bold, m + io, tb, title, fit(&font_bold, title, tpx, c->w * 6 / 10), C_ACCENT);
    }
    for (int i = 0; i < lo.nw; i++) {
        if (lo.page[lo.row[i]] != page) continue;
        Box b = {m + lo.col[i] * (lo.cw + gap), lo.ry[lo.row[i]], lo.cw * lo.span[i] + gap * (lo.span[i] - 1),
                 lo.rh[lo.row[i]]};
        if (lo.sect[lo.row[i]]) draw_section(c, lo.item[i], b);
        else draw_widget(c, lo.item[i], b);
        tap_add(b, jstr(lo.item[i], "tap", NULL));
    }
    /* A green dot by the title means fresh data; stale gets a label. */
    int r = hh / 9, cy = t0 + hh / 2;
    if (age < 0 && live && !wide) disc(c, c->w - m - r * 2, cy, r * 4 / 3, state_color(ST_OK));
    if (age >= 0) dim(c);
    if (age >= 0) {
        char a[32], sm[96];
        fmt_age(age, a, sizeof a);
        snprintf(sm, sizeof sm, "STALE %s", a);
        int px = fit(&font_bold, sm, tpx, c->w * 40 / 100);
        int bw = text_width(&font_bold, sm, px) + px;
        if (!wide) {
            rrect(c, c->w - m - bw, cy - px * 7 / 10, bw, px * 14 / 10, px / 3, state_color(ST_WARN));
            text(c, &font_bold, c->w - m - bw + px / 2, cy + ascent(&font_bold, px) / 2 - px / 8, sm, px, C_BG);
        }
        if (err) {
            int ep = fit(&font_regular, err, ty_L, c->w - 2 * m), ey = c->h - m - foot_h(), ea = ascent(&font_regular, ep);
            /* On the background, not over a full page's last row of cards. */
            fill(c, m - ep / 4, ey - ea - ep / 4, text_width(&font_regular, err, ep) + ep / 2, ea + ep / 2, C_BG);
            text(c, &font_regular, m, ey, err, ep, state_color(ST_WARN));
        }
    }
    draw_status(c);
    draw_dots(c);
}

/* ------------------------------------------------------------- settings */

/* Settings are honest about power: each brightness level is colored by its
 * measured cost, and turning the screen off is what saves power. */
enum { B_NONE, B_DIM, B_BRIGHT, B_SLEEP, B_THEME0 }; /* B_THEME0 + theme index */
typedef struct { Box b; int id; } Btn;
static Btn btns[16];
static int nbtns;
static int g_bright = -1;                              /* percent; -1 = leave alone */
static long bl_max;                                    /* max_brightness, 0 = unknown */

/* Measured device power at raw backlight levels (--backlight-power), sorted. */
static int npow, pow_raw[24], pow_mw[24];
static long bl_top(void) { return bl_max > 0 ? bl_max : npow ? pow_raw[npow - 1] : 255; }
static long bl_raw(int pct) {
    long raw = pct ? (bl_top() * pct + 50) / 100 : 0;
    return pct && !raw ? 1 : raw;
}
/* Extra power at a brightness percent, in percent of the darkest level;
 * -1 when the device has no measurements. */
static int bl_extra(int pct) {
    if (npow < 2) return -1;
    long r = bl_raw(pct), mw = pow_mw[npow - 1];
    for (int i = 1; i < npow; i++)
        if (r <= pow_raw[i]) {
            mw = pow_mw[i - 1] + (long)(pow_mw[i] - pow_mw[i - 1]) * (r - pow_raw[i - 1]) /
                 (pow_raw[i] - pow_raw[i - 1]);
            break;
        }
    if (r < pow_raw[0]) mw = pow_mw[0];
    return (int)((mw - pow_mw[0]) * 100 / pow_mw[0]);
}
/* Cost bands; up to 3 % is within measurement noise. */
static uint32_t cost_color(int extra) {
    return extra < 0 ? C_TEXT : extra <= 3 ? C_OK : extra <= 10 ? C_CAUTION :
           extra <= 25 ? C_WARN : extra <= 60 ? C_HOT : C_CRIT;
}
static int parse_power(const char *v) {
    npow = 0;
    while (*v && npow < 24) {
        int r, mw, n;
        if (sscanf(v, "%d:%d%n", &r, &mw, &n) != 2 || r < 0 || mw <= 0 ||
            (npow && r <= pow_raw[npow - 1])) return -1;
        pow_raw[npow] = r; pow_mw[npow++] = mw;
        v += n;
        if (*v == ',') v++;
        else if (*v) return -1;
    }
    return npow < 2 ? -1 : 0;
}

static void center_text(Canvas *c, Font *f, Box b, const char *s, int px, uint32_t col) {
    px = fit(f, s, px, b.w * 9 / 10);
    text(c, f, b.x + (b.w - text_width(f, s, px)) / 2, b.y + (b.h + ascent(f, px)) / 2 - px / 8, s, px, col);
}

static void button(Canvas *c, Box b, int id, const char *label, int enabled) {
    panel(c, b.x, b.y, b.w, b.h, b.h / 5, enabled ? C_LINE : C_CARD, enabled ? C_EDGE : 0);
    center_text(c, &font_bold, b, label, ty_T, enabled ? C_TEXT : C_LINE);
    if (enabled && nbtns < 16) btns[nbtns++] = (Btn){b, id};
}

/* A button drawn filled when it is the current choice. */
static void choice(Canvas *c, Box b, int id, const char *label, int selected) {
    if (!selected) { button(c, b, id, label, 1); return; }
    panel(c, b.x, b.y, b.w, b.h, b.h / 5, C_ACCENT, 0);
    center_text(c, &font_bold, b, label, ty_T, C_BG);
    if (nbtns < 16) btns[nbtns++] = (Btn){b, id};
}

static void draw_settings(Canvas *c) {
    nbtns = 0;
    fill(c, 0, 0, c->w, c->h, C_BG);
    /* Headings at 1.15x the minimum readable size, everything else at it. */
    int lpx = ty_T * 115 / 100, spx = ty_T, bh = ty_T * 2, barh = (c->w > c->h ? c->w : c->h) / 100;
    int m = marg(c), gap = m * 2 / 3, hh = c->w > c->h ? 0 : lpx * 17 / 10, tpx = lpx;
    /* Portrait stacks the cards; landscape puts theme and power on the right. */
    int wide = c->w > c->h, W = wide ? (c->w - 2 * m - gap * 2) / 2 : c->w - 2 * m;
    int pad = m * 3 / 2, iw = W - 2 * pad;
    char v[64], tt[32];
    int t0 = card_top(c);
    title_case(tt, sizeof tt, "Settings");
    snprintf(g_bar_icon, sizeof g_bar_icon, "sliders");
    if (wide) snprintf(g_bar_title, sizeof g_bar_title, "%s", tt), g_bar_age = -2;
    else {
        int tb = t0 + (hh + ascent(&font_bold, tpx)) / 2 - tpx / 8, s = icon_size(&font_bold, tpx);
        icon(c, g_bar_icon, m, tb - ascent(&font_bold, tpx) / 2 - s / 2, s, C_ACCENT, C_BG);
        text(c, &font_bold, m + s * 5 / 4, tb, tt, tpx, C_ACCENT);
    }

    /* Brightness */
    int y = t0 + hh + gap;
    int ch = pad + lpx + gap * 2 + barh * 2 + gap * 3 + bh + gap * 2 + spx + pad;
    panel(c, m, y, W, ch, m, C_CARD, C_EDGE);
    int cy = y + pad, x = m + pad;
    int is = icon_size(&font_bold, lpx), hb = cy + lpx * 8 / 10;
    icon(c, "sun", x, hb - ascent(&font_bold, lpx) / 2 - is / 2, is, C_ACCENT, C_CARD);
    text(c, &font_bold, x + is * 5 / 4, hb, "Brightness", lpx, C_TEXT);
    int extra = g_bright >= 0 ? bl_extra(g_bright) : -1;
    if (g_bright >= 0) snprintf(v, sizeof v, "%d %%", g_bright); else snprintf(v, sizeof v, "--");
    text(c, &font_bold, x + iw - text_width(&font_bold, v, lpx), cy + lpx * 8 / 10, v, lpx, cost_color(extra));
    cy += lpx + gap * 2;
    /* One segment per 5 % step, colored by its cost; steps above the
     * current level are dimmed. */
    int sg = barh / 2 > 2 ? barh / 2 : 2;
    for (int i = 0; i < 20; i++) {
        int x0 = x + i * (iw + sg) / 20, x1 = x + (i + 1) * (iw + sg) / 20 - sg;
        uint32_t col = cost_color(bl_extra((i + 1) * 5));
        if (g_bright < (i + 1) * 5) col = SHADE(col);
        if (th->cyber) fill(c, x0, cy, x1 - x0, barh * 2, col);
        else rrect(c, x0, cy, x1 - x0, barh * 2, barh / 2, col);
    }
    cy += barh * 2 + gap * 3;
    int hw = (iw - gap * 2) / 2;
    button(c, (Box){x, cy, hw, bh}, B_DIM, "Dimmer", g_bright != 5);
    button(c, (Box){x + hw + gap * 2, cy, hw, bh}, B_BRIGHT, "Brighter", g_bright != 100);
    cy += bh + gap * 2;
    if (extra < 0) snprintf(v, sizeof v, "Power not measured");
    else if (extra <= 3) snprintf(v, sizeof v, "Same power as darkest");
    else snprintf(v, sizeof v, "+%d %% power vs. darkest", extra);
    text(c, &font_regular, x, cy + ascent(&font_regular, spx), v, fit(&font_regular, v, spx, iw), extra < 0 ? C_DIM : cost_color(extra));

    /* Theme: one row of choices, or two rows when they would be cramped. */
    static const char *const tlabel[NTHEMES] = {"Dark", "Light", "E-paper", "Cyber"};
    int per = NTHEMES, need = 0;
    for (int i = 0; i < NTHEMES; i++) {
        int tw = text_width(&font_bold, tlabel[i], ty_T) + ty_T;
        if (tw > need) need = tw;
    }
    if (per * need + (per - 1) * gap * 2 > iw) per = (NTHEMES + 1) / 2;
    int rows = (NTHEMES + per - 1) / per;
    int bx = wide ? m + W + gap * 2 : m;
    if (wide) x = bx + pad; else y += ch + gap * 2;
    ch = pad + lpx + gap * 3 + rows * bh + (rows - 1) * gap * 2 + pad;
    panel(c, bx, y, W, ch, m, C_CARD, C_EDGE);
    cy = y + pad;
    text(c, &font_bold, x, cy + lpx * 8 / 10, "Theme", lpx, C_TEXT);
    cy += lpx + gap * 3;
    for (int i = 0; i < NTHEMES; i++) {
        int k = i % per, ry = cy + i / per * (bh + gap * 2);
        int x0 = x + k * (iw + gap * 2) / per, x1 = x + (k + 1) * (iw + gap * 2) / per - gap * 2;
        choice(c, (Box){x0, ry, x1 - x0, bh}, B_THEME0 + i, tlabel[i], th == &themes[i]);
    }

    /* Turning off is what saves power; the power key does the same. */
    int fy = c->h - m - foot_h() - gap - bh;
    text(c, &font_regular, bx, fy - gap * 2, "Power key: screen off and on", spx, C_DIM);
    button(c, (Box){bx, fy, W, bh}, B_SLEEP, "Turn off now", 1);
    is = icon_size(&font_bold, ty_T);
    icon(c, "power", bx + (W - text_width(&font_bold, "Turn off now", ty_T)) / 2 - is * 3 / 2,
         fy + (bh - is) / 2, is, C_TEXT, C_LINE);
    draw_status(c);
    draw_dots(c);
}

static int settings_hit(int x, int y) {
    for (int i = 0; i < nbtns; i++) {
        Box b = btns[i].b;
        if (x >= b.x && x < b.x + b.w && y >= b.y && y < b.y + b.h) return btns[i].id;
    }
    return B_NONE;
}

/* Apply a button. Returns 1 for "Turn off now". Brightness moves in
 * steps of 5 between 5 and 100 (0 would leave a lit panel showing nothing). */
static int settings_press(int id) {
    int b = g_bright < 0 ? 50 : g_bright;
    switch (id) {
    case B_DIM: g_bright = b <= 10 ? 5 : ((b + 4) / 5 - 1) * 5; break;
    case B_BRIGHT: g_bright = b >= 95 ? 100 : (b / 5 + 1) * 5; break;
    case B_SLEEP: return 1;
    default:
        if (id >= B_THEME0 && id < B_THEME0 + NTHEMES) th = &themes[id - B_THEME0];
    }
    return 0;
}

/* State file: "brightness=N" and "theme=NAME"; unknown lines are ignored. */
static const char *state_path = "/var/lib/odm-render/settings";
static void settings_load(void) {
    FILE *f = fopen(state_path, "r");
    if (!f) return;
    char line[64], name[32];
    int b, t;
    while (fgets(line, sizeof line, f)) {
        if (sscanf(line, "brightness=%d", &b) == 1 && b >= 0 && b <= 100) g_bright = b;
        else if (sscanf(line, "theme=%31s", name) == 1 && (t = theme_find(name)) >= 0) th = &themes[t];
    }
    fclose(f);
}
static void settings_save(void) {
    char tmp[300];
    fprintf(stderr, "%s: settings saved\n", progname);
    snprintf(tmp, sizeof tmp, "%s.tmp", state_path);
    FILE *f = fopen(tmp, "w");
    if (!f) { perror(tmp); return; }
    if (g_bright >= 0) fprintf(f, "brightness=%d\n", g_bright);
    fprintf(f, "theme=%s\n", th->name);
    if (fclose(f) || rename(tmp, state_path)) perror(state_path);
}

/* -------------------------------------------------------------- battery */

/* The device's own battery, drawn by the renderer like the settings screen so
 * frontends never see it. It is read from the kernel's power_supply class,
 * only when a poll is due anyway (no extra wakeups): on every poll while the
 * screen is shown, otherwise once a minute, so a hot or failing battery can
 * still wake the panel. A sample every 5 minutes keeps 6 hours of history. */
static const char *ps_dir = "/sys/class/power_supply";
static char bat_dir[300], chg_dir[300];
#define NOVAL LONG_MIN
#define BAT_TEMP_WARN 450 /* tenths of a degree C; chargers stop near 45 */
#define BAT_TEMP_CRIT 550
#define BAT_VREG_WARN 4100000 /* uV; a higher ceiling keeps a Li-ion near 100 % */
enum { BAT_HIST = 72, BAT_STEP = 300, BAT_IDLE_EVERY = 60 };

static void ps_str(const char *dir, const char *name, char *out, size_t len) {
    char p[400];
    snprintf(p, sizeof p, "%s/%s", dir, name);
    out[0] = 0;
    FILE *f = fopen(p, "r");
    if (!f) return;
    if (!fgets(out, (int)len, f)) out[0] = 0;
    fclose(f);
    /* Keep it JSON-safe: printable ASCII without quotes or backslashes. */
    char *o = out;
    for (char *s = out; *s; s++)
        if (*s >= ' ' && *s < 127 && *s != '"' && *s != '\\') *o++ = *s;
    *o = 0;
}
static long ps_long(const char *dir, const char *name) {
    char b[64], *e;
    ps_str(dir, name, b, sizeof b);
    long v = strtol(b, &e, 10);
    return e == b ? NOVAL : v;
}

/* Battery: the first "Battery" supply that reports a charge level (a fuel
 * gauge). Charger: the supply with a charge ceiling, else any external one. */
static void bat_find(void) {
    DIR *d = opendir(ps_dir);
    if (!d) return;
    char p[300], t[32], chg_any[300] = "";
    struct dirent *e;
    bat_dir[0] = chg_dir[0] = 0;
    while ((e = readdir(d))) {
        if (e->d_name[0] == '.') continue;
        snprintf(p, sizeof p, "%s/%s", ps_dir, e->d_name);
        ps_str(p, "type", t, sizeof t);
        if (!strcmp(t, "Battery")) {
            if (!bat_dir[0] && ps_long(p, "capacity") != NOVAL) snprintf(bat_dir, sizeof bat_dir, "%s", p);
        } else if (ps_long(p, "constant_charge_voltage") != NOVAL) {
            if (!chg_dir[0]) snprintf(chg_dir, sizeof chg_dir, "%s", p);
        } else if (!chg_any[0] && ps_long(p, "online") != NOVAL) {
            snprintf(chg_any, sizeof chg_any, "%s", p);
        }
    }
    closedir(d);
    if (!chg_dir[0]) memcpy(chg_dir, chg_any, sizeof chg_dir);
}

static struct {
    long cap, temp, uv, ua, full, design, cycles, vreg, online;
    char health[32], cstat[32], chealth[32];
} bat;
static int hist_temp[BAT_HIST], hist_cap[BAT_HIST], nhist;
static int g_bat_st, g_bat_hot, g_bat_fault; /* for the status bar and the dots */
static long hist_next;

/* Read the supplies; returns 0 when the device has no fuel gauge. */
static int bat_sample(long now) {
    if (!bat_dir[0]) bat_find();
    if (!bat_dir[0]) return 0;
    bat.cap = ps_long(bat_dir, "capacity");
    bat.temp = ps_long(bat_dir, "temp");
    bat.uv = ps_long(bat_dir, "voltage_now");
    bat.ua = ps_long(bat_dir, "current_now");
    bat.full = ps_long(bat_dir, "charge_full");
    bat.design = ps_long(bat_dir, "charge_full_design");
    bat.cycles = ps_long(bat_dir, "cycle_count");
    ps_str(bat_dir, "health", bat.health, sizeof bat.health);
    bat.vreg = bat.online = NOVAL;
    bat.cstat[0] = bat.chealth[0] = 0;
    if (chg_dir[0]) {
        bat.vreg = ps_long(chg_dir, "constant_charge_voltage");
        bat.online = ps_long(chg_dir, "online");
        ps_str(chg_dir, "status", bat.cstat, sizeof bat.cstat);
        ps_str(chg_dir, "health", bat.chealth, sizeof bat.chealth);
    }
    if (now >= hist_next) {
        if (nhist == BAT_HIST) {
            memmove(hist_temp, hist_temp + 1, sizeof hist_temp - sizeof *hist_temp);
            memmove(hist_cap, hist_cap + 1, sizeof hist_cap - sizeof *hist_cap);
            nhist--;
        }
        hist_temp[nhist] = bat.temp == NOVAL ? INT_MIN : (int)bat.temp;
        hist_cap[nhist++] = bat.cap == NOVAL ? INT_MIN : (int)bat.cap;
        hist_next = now + BAT_STEP;
    }
    return 1;
}

static const char *bat_state_rank(const char *a, const char *b) {
    static const char *order[] = {"ok", "unknown", "warn", "crit"};
    int ia = 0, ib = 0;
    for (int i = 0; i < 4; i++) {
        if (!strcmp(a, order[i])) ia = i;
        if (!strcmp(b, order[i])) ib = i;
    }
    return ia >= ib ? a : b;
}

/* The battery as a version 1 frame, so it is laid out, themed and paged like
 * any dashboard. */
static void bat_frame(char *out, size_t len, long ts) {
    size_t n = 0;
#define OUT(...) (n += (size_t)snprintf(out + n, n < len ? len - n : 0, __VA_ARGS__))
    if (!bat_dir[0]) {
        OUT("{\"v\":1,\"ts\":%ld,\"title\":\"Battery\",\"icon\":\"battery\",\"cols\":1,\"widgets\":[{\"type\":\"status\",\"span\":1,"
            "\"label\":\"Battery\",\"value\":\"not found\",\"state\":\"unknown\"}]}", ts);
        g_bat_st = ST_NONE;
        return;
    }
    int plugged = bat.online > 0;
    const char *tstate = bat.temp == NOVAL ? "unknown" : bat.temp >= BAT_TEMP_CRIT ? "crit" :
                         bat.temp >= BAT_TEMP_WARN ? "warn" : "ok";
    int hgood = !bat.health[0] || !strcmp(bat.health, "Good");
    int cgood = !bat.chealth[0] || !strcmp(bat.chealth, "Good");
    const char *hstate = hgood && cgood ? "ok" : "crit";
    const char *vstate = bat.vreg == NOVAL ? "unknown" : bat.vreg > BAT_VREG_WARN ? "warn" : "ok";
    int wear = bat.full > 0 && bat.design > 0 ? (int)((bat.full * 100 + bat.design / 2) / bat.design) : -1;
    const char *wstate = wear < 0 ? "unknown" : wear >= 80 ? "ok" : wear >= 50 ? "warn" : "crit";
    const char *worst = bat_state_rank(bat_state_rank(tstate, hstate), vstate);
    g_bat_st = parse_state(worst);
    g_bat_hot = !strcmp(tstate, "warn") || !strcmp(tstate, "crit");
    g_bat_fault = !strcmp(hstate, "crit");
    const char *word = bat.online == NOVAL ? "No charger found" : !plugged ? "On battery" :
                       !strcmp(bat.cstat, "Charging") ? "Charging" : "Plugged in";

    OUT("{\"v\":1,\"ts\":%ld,\"title\":\"Battery\",\"icon\":\"battery\",\"cols\":2,\"widgets\":[", ts);
    OUT("{\"type\":\"status\",\"span\":2,\"label\":\"Battery\",\"value\":\"%s\",\"state\":\"%s\"},", word, worst);
    if (bat.cap != NOVAL) OUT("{\"type\":\"bar\",\"label\":\"Charge\",\"value\":%ld,\"max\":100,\"unit\":\"%%\"},", bat.cap);
    if (bat.temp != NOVAL) OUT("{\"type\":\"value\",\"label\":\"Temperature\",\"icon\":\"thermo\",\"value\":%.1f,\"unit\":\"\u00b0C\",\"state\":\"%s\"},", bat.temp / 10.0, tstate);
    if (bat.uv != NOVAL) OUT("{\"type\":\"value\",\"label\":\"Voltage\",\"icon\":\"bolt\",\"value\":%.2f,\"unit\":\"V\"},", bat.uv / 1e6);
    if (bat.ua != NOVAL) OUT("{\"type\":\"value\",\"label\":\"Current\",\"value\":%ld,\"unit\":\"mA\"},", bat.ua / 1000);
    if (bat.vreg != NOVAL) OUT("{\"type\":\"text\",\"label\":\"Charge limit\",\"value\":\"%.2f V\",\"state\":\"%s\"},", bat.vreg / 1e6, vstate);
    OUT("{\"type\":\"text\",\"label\":\"Health\",\"value\":\"%s%s\",\"state\":\"%s\"},",
        !cgood ? "Charger: " : "", !cgood ? bat.chealth : bat.health[0] ? bat.health : "-", hstate);
    if (wear >= 0) {
        OUT("{\"type\":\"status\",\"span\":2,\"label\":\"Wear\",\"value\":\"%d %% of new\",\"state\":\"%s\"},", wear, wstate);
        OUT("{\"type\":\"bar\",\"span\":2,\"label\":\"Holds when full\",\"value\":%ld,\"max\":%ld,\"unit\":\"mAh\",\"state\":\"%s\"},",
            bat.full / 1000, bat.design / 1000, wstate);
        if (bat.cycles != NOVAL) OUT("{\"type\":\"value\",\"span\":2,\"label\":\"Charge cycles\",\"value\":%ld},", bat.cycles);
    }
    for (int k = 0; k < 2; k++) {
        int *h = k ? hist_cap : hist_temp;
        OUT(k ? "{\"type\":\"sparkline\",\"label\":\"Charge, 6 h\",\"max\":100,\"unit\":\"%%\",\"values\":["
              : "{\"type\":\"sparkline\",\"label\":\"Temp, 6 h\",\"max\":60,\"unit\":\"\u00b0C\","
                "\"state\":\"%s\",\"values\":[", tstate);
        for (int i = 0; i < nhist; i++) {
            if (h[i] == INT_MIN) OUT("%snull", i ? "," : "");
            else if (k) OUT("%s%d", i ? "," : "", h[i]);
            else OUT("%s%.1f", i ? "," : "", h[i] / 10.0);
        }
        OUT("]}%s", k ? "" : ",");
    }
    OUT("]}");
#undef OUT
    if (n >= len) out[0] = 0;
}

/* ----------------------------------------------------------- status bar */

/* Wi-Fi link, from nl80211 (this kernel has no wireless extensions, so no
 * /proc/net/wireless): the first interface with a phy80211 link and the
 * signal of the access point it is associated with. Read on every frame
 * poll, so it adds no wakeups. -1: no Wi-Fi device, 0: not connected,
 * 1-4: signal bars. */
static int g_wifi = -1;
static int wifi_bars(int dbm) { return dbm >= -60 ? 4 : dbm >= -67 ? 3 : dbm >= -75 ? 2 : 1; }
#ifdef __linux__
static int nl_fd = -1, nl_family, nl_seq, wifi_ifi, wifi_dbm, wifi_assoc;
#define NLA_PTR(a) ((void *)((char *)(a) + NLA_HDRLEN))
#define NLA_FOR(a, len) \
    for (; (len) >= NLA_HDRLEN && (a)->nla_len >= NLA_HDRLEN && (a)->nla_len <= (len); \
         (len) -= NLA_ALIGN((a)->nla_len), (a) = (struct nlattr *)((char *)(a) + NLA_ALIGN((a)->nla_len)))
static void nl_family_cb(struct nlattr *a, int len) {
    NLA_FOR(a, len) if ((a->nla_type & NLA_TYPE_MASK) == CTRL_ATTR_FAMILY_ID) nl_family = *(uint16_t *)NLA_PTR(a);
}
static void nl_station_cb(struct nlattr *a, int len) {
    NLA_FOR(a, len) if ((a->nla_type & NLA_TYPE_MASK) == NL80211_ATTR_STA_INFO) {
        struct nlattr *si = NLA_PTR(a);
        int sl = a->nla_len - NLA_HDRLEN;
        wifi_assoc = 1;
        NLA_FOR(si, sl) if ((si->nla_type & NLA_TYPE_MASK) == NL80211_STA_INFO_SIGNAL) wifi_dbm = *(int8_t *)NLA_PTR(si);
    }
}
/* One generic netlink request with one attribute; cb sees each reply's
 * attributes. Returns 0 when the kernel answered without an error. */
static int nl_call(int family, int cmd, int dump, int atype, const void *adata, int alen,
                   void (*cb)(struct nlattr *, int)) {
    static union { struct nlmsghdr n; char b[8192]; } m;
    struct nlmsghdr *n = &m.n;
    memset(m.b, 0, 128);
    struct genlmsghdr *g = NLMSG_DATA(n);
    g->cmd = (uint8_t)cmd;
    g->version = 1;
    struct nlattr *a = (struct nlattr *)((char *)g + GENL_HDRLEN);
    a->nla_type = (uint16_t)atype;
    a->nla_len = (uint16_t)(NLA_HDRLEN + alen);
    memcpy(NLA_PTR(a), adata, (size_t)alen);
    n->nlmsg_len = NLMSG_LENGTH(GENL_HDRLEN) + NLA_ALIGN(a->nla_len);
    n->nlmsg_type = (uint16_t)family;
    n->nlmsg_flags = NLM_F_REQUEST | (dump ? NLM_F_DUMP : 0);
    n->nlmsg_seq = (uint32_t)++nl_seq;
    struct sockaddr_nl k = {.nl_family = AF_NETLINK};
    if (sendto(nl_fd, m.b, n->nlmsg_len, 0, (struct sockaddr *)&k, sizeof k) < 0) return -1;
    for (;;) {
        int r = (int)recv(nl_fd, m.b, sizeof m.b, 0);
        if (r <= 0) return -1;
        for (int off = 0; off + (int)sizeof *n <= r;) {
            n = (struct nlmsghdr *)(m.b + off);
            int len = (int)n->nlmsg_len;
            if (len < (int)sizeof *n || off + len > r) break;
            off += NLMSG_ALIGN(len);
            if (n->nlmsg_seq != (uint32_t)nl_seq) continue;
            if (n->nlmsg_type == NLMSG_DONE) return 0;
            if (n->nlmsg_type == NLMSG_ERROR) return ((struct nlmsgerr *)NLMSG_DATA(n))->error ? -1 : 0;
            cb((struct nlattr *)((char *)NLMSG_DATA(n) + GENL_HDRLEN), len - (int)NLMSG_LENGTH(GENL_HDRLEN));
            if (!(n->nlmsg_flags & NLM_F_MULTI)) return 0;
        }
    }
}
static void wifi_read(void) {
    if (nl_fd < 0) {
        nl_fd = socket(AF_NETLINK, SOCK_RAW | SOCK_CLOEXEC, NETLINK_GENERIC);
        if (nl_fd < 0) return;
        struct timeval tv = {0, 250000}; /* never let a reply stall the loop */
        setsockopt(nl_fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    }
    if (!nl_family) nl_call(GENL_ID_CTRL, CTRL_CMD_GETFAMILY, 0, CTRL_ATTR_FAMILY_NAME, "nl80211", 8, nl_family_cb);
    if (!wifi_ifi && nl_family) {
        DIR *d = opendir("/sys/class/net");
        char p[300];
        for (struct dirent *e; d && !wifi_ifi && (e = readdir(d));) {
            snprintf(p, sizeof p, "/sys/class/net/%s", e->d_name);
            char q[320];
            snprintf(q, sizeof q, "%s/phy80211", p);
            long i = e->d_name[0] != '.' && !access(q, F_OK) ? ps_long(p, "ifindex") : NOVAL;
            if (i != NOVAL && i > 0) wifi_ifi = (int)i;
        }
        if (d) closedir(d);
    }
    if (!wifi_ifi) { g_wifi = -1; return; }
    uint32_t ifi = (uint32_t)wifi_ifi;
    wifi_assoc = wifi_dbm = 0;
    if (nl_call(nl_family, NL80211_CMD_GET_STATION, 1, NL80211_ATTR_IFINDEX, &ifi, 4, nl_station_cb)) {
        wifi_ifi = 0; /* the interface went away; look again next time */
        g_wifi = 0;
        return;
    }
    g_wifi = !wifi_assoc ? 0 : wifi_dbm ? wifi_bars(wifi_dbm) : 4;
}
#endif

/* Status bar text for the battery: the charge, or what is wrong. */
static void bat_status(char *out, size_t len) {
    out[0] = 0;
    if (!bat_dir[0] || bat.cap == NOVAL) return;
    if (g_bat_hot) snprintf(out, len, "%.0f \xc2\xb0" "C", bat.temp / 10.0);
    else if (g_bat_fault) snprintf(out, len, "Fault");
    else snprintf(out, len, "%ld %%", bat.cap);
}

static const char *const wday[] = {"Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"};
static const char *const mon[] = {"Jan", "Feb", "Mar", "Apr", "May", "Jun",
                                  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"};

/* Time and date on the left; Wi-Fi and battery on the right. Drawn last on
 * a band of its own, so it stays readable on the dimmed stale screen. */
static void draw_status(Canvas *c) {
    int m = marg(c), px = ty_T, top = card_top(c), y0 = m / 2;
    fill(c, 0, 0, c->w, top, C_BG);
    if (th->cyber) fill(c, m, top - 2, c->w - 2 * m, 2, C_EDGE);
    int base = y0 + (top - y0 + ascent(&font_bold, px)) / 2 - px / 8, ih = ascent(&font_bold, px);
    char s[48];
    int r = c->w - m; /* right edge, moving left */
    bat_status(s, sizeof s);
    if (s[0]) {
        uint32_t col = g_bat_st == ST_WARN || g_bat_st == ST_CRIT ? state_color(g_bat_st) : C_TEXT;
        r -= text_width(&font_bold, s, px);
        text(c, &font_bold, r, base, s, px, col);
        /* Battery icon: outline, nub, and a fill for the charge. */
        int t = ih / 9 > 2 ? ih / 9 : 2, bw = ih * 17 / 10, nw = t * 2;
        r -= px / 3 + nw + bw;
        rrect(c, r, base - ih, bw, ih, t * 2, col);
        rrect(c, r + t, base - ih + t, bw - 2 * t, ih - 2 * t, t, C_BG);
        int fw = (int)((bw - 4 * t) * (bat.cap < 0 ? 0 : bat.cap > 100 ? 100 : bat.cap) / 100);
        if (fw > 0) fill(c, r + 2 * t, base - ih + 2 * t, fw, ih - 4 * t, col);
        fill(c, r + bw, base - ih * 2 / 3, nw, ih / 3, col);
    }
    if (g_wifi == 0) {
        const char *no = "No Wi-Fi";
        r -= px / 2 + text_width(&font_bold, no, px);
        text(c, &font_bold, r, base, no, px, state_color(ST_CRIT));
    } else if (g_wifi > 0) {
        /* Four bars; one lit bar is a weak link. */
        int bw = ih / 4, sg = ih / 8;
        r -= px / 2 + 4 * bw + 3 * sg;
        for (int k = 0; k < 4; k++) {
            int bh = ih * (k + 1) / 4;
            uint32_t col = k >= g_wifi ? C_LINE : g_wifi == 1 ? state_color(ST_WARN) : C_TEXT;
            fill(c, r + k * (bw + sg), base - bh, bw, bh, col);
        }
    }
    /* Landscape: the card's title in the middle, with the fresh dot or the
     * stale badge; it gives way to the right side when they would touch. */
    if (g_bar_title[0]) {
        int is = icon_size(&font_bold, px), io = icon_id(g_bar_icon) < 0 ? 0 : is * 5 / 4;
        int tw = io + text_width(&font_bold, g_bar_title, px), dot = ih / 3, bw = 0;
        char a[16], sm[32];
        if (g_bar_age >= 0) {
            fmt_age(g_bar_age, a, sizeof a);
            snprintf(sm, sizeof sm, "STALE %s", a);
            bw = text_width(&font_bold, sm, px) + px;
        }
        int extra = g_bar_age >= 0 ? px / 2 + bw : g_bar_age == -1 ? dot * 4 : 0;
        int tx = (c->w - tw - extra) / 2;
        if (tx + tw + extra > r - px) tx = r - px - tw - extra;
        if (io) icon(c, g_bar_icon, tx, base - ih / 2 - is / 2, is, C_ACCENT, C_BG);
        text(c, &font_bold, tx + io, base, g_bar_title, px, C_ACCENT);
        if (g_bar_age == -1) disc(c, tx + tw + dot * 5 / 2, base - ih / 2, dot, state_color(ST_OK));
        if (g_bar_age >= 0) {
            int bx = tx + tw + px / 2;
            rrect(c, bx, base - ih - px / 5, bw, ih + px * 2 / 5, px / 3, state_color(ST_WARN));
            text(c, &font_bold, bx + px / 2, base, sm, px, C_BG);
        }
        r = tx;
    }
    /* Left: the time, then the date, without the weekday if it would crowd. */
    if (g_bar_noclock) return;
    struct tm tm;
    localtime_r(&g_clock, &tm);
    snprintf(s, sizeof s, "%d:%02d %s", tm.tm_hour % 12 ? tm.tm_hour % 12 : 12, tm.tm_min, tm.tm_hour < 12 ? "AM" : "PM");
    int x = m + text(c, &font_bold, m, base, s, px, C_TEXT) + px / 2;
    snprintf(s, sizeof s, "%s, %s %d", wday[tm.tm_wday], mon[tm.tm_mon], tm.tm_mday);
    if (x + text_width(&font_regular, s, px) > r - px) snprintf(s, sizeof s, "%s %d", mon[tm.tm_mon], tm.tm_mday);
    if (x + text_width(&font_regular, s, px) <= r - px / 2) text(c, &font_regular, x, base, s, px, C_DIM);
}

/* ---------------------------------------------------------------- clock */

/* Seven-segment digits drawn as shapes, not a font: segments a-g as bits 0-6. */
static const unsigned char seg7[10] = {0x3f, 0x06, 0x5b, 0x4f, 0x66, 0x6d, 0x7d, 0x07, 0x7f, 0x6f};

/* One segment: a bar of thickness t with 45-degree points at both ends,
 * from tip (x, y) along x (or along y when vert), len long; antialiased tips. */
static void seg_bar(Canvas *c, int x, int y, int len, int t, int vert, uint32_t col) {
    for (int j = 0; j < t; j++) {
        float d = fabsf(j + 0.5f - t / 2.0f), a0 = d, a1 = len - d;
        if (a1 <= a0) continue;
        for (int i = (int)a0; i < (int)ceilf(a1); i++) {
            float cov = fminf(i + 1.0f, a1) - fmaxf((float)i, a0);
            int al = cov >= 1 ? 255 : (int)(cov * 255);
            if (vert) blend(c, x - t / 2 + j, y + i, col, al);
            else blend(c, x + i, y - t / 2 + j, col, al);
        }
    }
}

static void digit7(Canvas *c, int x, int y, int W, int H, int t, int d, uint32_t col) {
    if (d < 0 || d > 9) return;
    int g = t / 8 > 1 ? t / 8 : 1, m = seg7[d], hl = W - t - 2 * g, vl = H / 2 - t - 2 * g;
    int xl = x + t / 2, xr = x + W - t / 2, yt = y + t / 2, ym = y + H / 2, yb = y + H - t / 2;
    if (m & 1) seg_bar(c, xl + g, yt, hl, t, 0, col);           /* a */
    if (m & 2) seg_bar(c, xr, yt + g, vl, t, 1, col);           /* b */
    if (m & 4) seg_bar(c, xr, ym + g, vl, t, 1, col);           /* c */
    if (m & 8) seg_bar(c, xl + g, yb, hl, t, 0, col);           /* d */
    if (m & 16) seg_bar(c, xl, ym + g, vl, t, 1, col);          /* e */
    if (m & 32) seg_bar(c, xl, yt + g, vl, t, 1, col);          /* f */
    if (m & 64) seg_bar(c, xl + g, ym, hl, t, 0, col);          /* g */
}

static const char *const wday_full[] = {"Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"};
static const char *const mon_full[] = {"January", "February", "March", "April", "May", "June", "July",
                                       "August", "September", "October", "November", "December"};

/* A classic digital clock: 12-hour H:MM in white segments on black, AM/PM
 * beside it, the date under it. Positions are fixed, like a real clock, so a
 * one-digit hour leaves its place dark. No seconds: one redraw a minute. */
static void draw_clock(Canvas *c) {
    const Theme *keep = th;
    th = &clock_face;
    fill(c, 0, 0, c->w, c->h, C_BG);
    g_bar_title[0] = g_bar_icon[0] = 0;
    struct tm tm;
    localtime_r(&g_clock, &tm);
    int h12 = tm.tm_hour % 12 ? tm.tm_hour % 12 : 12;
    const char *ap = tm.tm_hour < 12 ? "AM" : "PM";
    char date[64];
    snprintf(date, sizeof date, "%s, %s %d, %d", wday_full[tm.tm_wday], mon_full[tm.tm_mon], tm.tm_mday,
             tm.tm_year + 1900);

    int m = marg(c), top = card_top(c), bot = c->h - m - foot_h(), A = bot - top - m;
    int dpx = fit(&font_regular, date, ty_T * 16 / 10, c->w - 4 * m), apx = ty_T * 14 / 10;
    int aw = text_width(&font_bold, ap, apx);
    /* Digit height H: the largest that fits the width and leaves room for the date. */
    int H = (A - dpx * 2) * 9 / 10;
    for (;; H -= H / 50 + 1) {
        int W = H * 11 / 20, sp = W / 4;
        if (4 * W + 4 * sp + W / 3 + aw <= c->w - 4 * m || H < ty_T) break;
    }
    int W = H * 11 / 20, sp = W / 4, t = H / 9, cw = W / 3;
    int dg[4] = {h12 >= 10 ? 1 : -1, h12 % 10, tm.tm_min / 10, tm.tm_min % 10};
    /* Center what is lit: skip the dark first place and the empty left of a 1. */
    int off = dg[0] < 0 ? W + sp + (dg[1] == 1 ? W - t : 0) : W - t;
    int total = 4 * W + 4 * sp + cw + aw, x = (c->w - (total - off)) / 2 - off;
    int y = top + (A - (H + dpx * 2)) / 2 + m / 2;
    for (int i = 0; i < 4; i++) {
        digit7(c, x, y, W, H, t, dg[i], C_TEXT);
        x += W + sp;
        if (i == 1) { /* colon */
            int cx = x - sp / 2 + cw / 2 - t / 2;
            fill(c, cx, y + H * 3 / 10 - t / 2, t, t, C_TEXT);
            fill(c, cx, y + H * 7 / 10 - t / 2, t, t, C_TEXT);
            x += cw;
        }
    }
    text(c, &font_bold, x, y + ascent(&font_bold, apx), ap, apx, C_TEXT);
    text(c, &font_regular, (c->w - text_width(&font_regular, date, dpx)) / 2, y + H + dpx * 2 - dpx / 3, date,
         dpx, C_TEXT);
    g_bar_noclock = 1;
    draw_status(c);
    g_bar_noclock = 0;
    draw_dots(c);
    th = keep;
}

static int nbat(void) { return bat_dir[0] ? g_batdeck.npages : 0; }
static int src_first(int k) { /* card index of frontend k's first page */
    int n = 0;
    for (int j = 0; j < k && j < g_nsrc; j++) n += g_decks[j].npages;
    return n;
}
static int ndash(void) { return src_first(g_nsrc); }
static int card_count(void) { return ndash() + nbat() + 2; }
static int card_index(void) {
    return g_view == V_DASH ? src_first(g_src) + g_decks[g_src].page
           : g_view == V_BAT && nbat() ? ndash() + g_batdeck.page
           : g_view == V_CLOCK ? ndash() + nbat() : card_count() - 1;
}
/* The deck and page of card i, or NULL for the clock and settings. With
 * src set, also which frontend. */
static Deck *card_deck(int i, int *page, int *src) {
    for (int k = 0; k < g_nsrc; k++) {
        if (i < g_decks[k].npages) { *page = i; if (src) *src = k; return &g_decks[k]; }
        i -= g_decks[k].npages;
    }
    if (i < nbat()) { *page = i; return &g_batdeck; }
    return NULL;
}
/* Show card i; returns 0 if there is no such card. */
static int card_go(int i) {
    int p, k = 0;
    if (i < 0 || i >= card_count()) return 0;
    Deck *d = card_deck(i, &p, &k);
    if (d) d->page = p, g_view = d == &g_batdeck ? V_BAT : V_DASH, g_src = d == &g_batdeck ? g_src : k;
    else g_view = i == ndash() + nbat() ? V_CLOCK : V_SET;
    return 1;
}
/* Move d cards, wrapping at the ends; returns 0 if there is only one. */
static int card_step(int d) {
    int n = card_count();
    return n > 1 && card_go(((card_index() + d) % n + n) % n);
}

/* One dot per card, colored by the worst state on it (settings: none); a
 * ring marks the card shown. */
static void draw_dots(Canvas *c) {
    int n = card_count(), cur = card_index(), r = ty_T / 5, sp = r * 4, m = marg(c);
    int cy = c->h - m - foot_h() / 2, x0 = (c->w - (n - 1) * sp) / 2;
    fill(c, 0, c->h - m - foot_h(), c->w, foot_h() + m, C_BG);
    for (int i = 0; i < n; i++) {
        int p;
        Deck *d = card_deck(i, &p, NULL);
        int st = d ? d->worst[p] : ST_NONE;
        uint32_t col = st ? state_color(st) : C_DIM;
        int cx = x0 + i * sp;
        if (i == cur) { disc(c, cx, cy, r * 3 / 2, C_TEXT); disc(c, cx, cy, r * 3 / 2 - 3, C_BG); }
        disc(c, cx, cy, i == cur ? r : r * 3 / 4, col);
    }
}

/* ------------------------------------------------------------- overview */

/* A grid with a tile per card: its title, what is on it, and its worst state
 * like a widget's (outline and bar; e-paper by shape). The dot in the corner
 * matches the dots below, ringed on the card shown. A tap on a tile jumps
 * there; a tap elsewhere, a swipe or GRID_MS without a touch closes it. */
enum { GRID_MS = 10000 };
static int g_grid, g_ntiles;
static Box g_tiles[MAXW];

static void card_info(int i, char *title, size_t tl, char *sub, size_t sl, int *st, const char **ic) {
    *st = ST_NONE;
    sub[0] = 0;
    int p;
    Deck *d = card_deck(i, &p, NULL);
    if (d) {
        snprintf(title, tl, d->npages > 1 ? "%s %d" : "%s",
                 d->title[0] ? d->title : d == &g_batdeck ? "Battery" : "Dashboard", p + 1);
        snprintf(sub, sl, "%s", d->sum[p]);
        *st = d->worst[p];
        *ic = d->icon;
    } else if (i == ndash() + nbat()) {
        *ic = "clock";
        struct tm tm;
        localtime_r(&g_clock, &tm);
        title_case(title, tl, "Clock");
        snprintf(sub, sl, "%d:%02d %s", tm.tm_hour % 12 ? tm.tm_hour % 12 : 12, tm.tm_min, tm.tm_hour < 12 ? "AM" : "PM");
    } else {
        title_case(title, tl, "Settings");
        snprintf(sub, sl, "Brightness, Theme, Power");
        *ic = "sliders";
    }
}

/* Lay a comma list on up to lines lines of maxw, lh apart, ending in "+N"
 * for the items left out. Draws only when c is set; returns the lines used. */
static int list_lines(Canvas *c, int x, int y, const char *s, int px, int maxw, int lines, int lh, uint32_t col) {
    const char *it[32];
    int il[32], n = 0, i = 0, l = 0;
    for (const char *p = s; *p && n < 32;) {
        const char *e = strstr(p, ", ");
        it[n] = p, il[n++] = e ? (int)(e - p) : (int)strlen(p);
        p = e ? e + 2 : p + strlen(p);
    }
    for (; l < lines && i < n; l++) {
        char buf[128] = "", tr[128], full[140];
        int k = i, cut = 0;
        for (; k < n; k++) {
            snprintf(tr, sizeof tr, "%s%s%.*s", buf, k > i ? ", " : "", il[k], it[k]);
            if (l == lines - 1 && k < n - 1) snprintf(full, sizeof full, "%s, +%d", tr, n - k - 1);
            else snprintf(full, sizeof full, "%s", tr);
            if (text_width(&font_regular, full, px) > maxw) {
                /* An item too wide for a line of its own is only counted. */
                if (k == i) snprintf(buf, sizeof buf, "+%d", n - i), k = n, cut = 1;
                break;
            }
            memcpy(buf, tr, sizeof buf);
        }
        if (!cut && l == lines - 1 && k < n) snprintf(buf + strlen(buf), sizeof buf - strlen(buf), ", +%d", n - k);
        if (c) text(c, &font_regular, x, y + l * lh, buf, px, col);
        i = k;
    }
    return l;
}

static void draw_grid(Canvas *c) {
    fill(c, 0, 0, c->w, c->h, C_BG);
    g_bar_title[0] = g_bar_icon[0] = 0;
    set_type(10);
    int m = marg(c), gap = m * 2 / 3, wide = c->w > c->h, t0 = card_top(c), hh = wide ? 0 : ty_M * 17 / 10;
    char tt[32];
    title_case(tt, sizeof tt, "All cards");
    if (wide) snprintf(g_bar_title, sizeof g_bar_title, "%s", tt), g_bar_age = -2;
    else text(c, &font_bold, m, t0 + (hh + ascent(&font_bold, ty_M)) / 2 - ty_M / 8, tt, ty_M, C_ACCENT);
    int n = card_count(), cur = card_index();
    int cols = wide ? (n <= 4 ? 2 : n <= 9 ? 3 : 4) : (n <= 3 ? 1 : 2), rows = (n + cols - 1) / cols;
    int top = t0 + hh + gap, bot = c->h - m - foot_h() - gap;
    int tw = (c->w - 2 * m - (cols - 1) * gap) / cols, tht = (bot - top - (rows - 1) * gap) / rows;
    int L = ty_L, pad = PAD, acc = ACC, r = ty_T / 5, lh = ty_T * 3 / 2;
    int iw = tw - 2 * pad - acc - r * 4, tpx = ty_M;
    /* One title size for every tile: the largest that fits them all, with
     * the card's icon in front. */
    for (int i = 0; i < n; i++) {
        char title[96], sub[128];
        const char *ic = "";
        int st;
        card_info(i, title, sizeof title, sub, sizeof sub, &st, &ic);
        int f = fit(&font_bold, title, ty_M, iw);
        if (f < tpx) tpx = f;
    }
    int lines = (tht - 2 * pad - tpx * 13 / 10) / lh;
    lines = lines < 1 ? 1 : lines > 3 ? 3 : lines;
    g_ntiles = 0;
    for (int i = 0; i < n && i < MAXW; i++) {
        Box b = {m + i % cols * (tw + gap), top + i / cols * (tht + gap), tw, tht};
        char title[96], sub[128];
        const char *ic = "";
        int st;
        card_info(i, title, sizeof title, sub, sizeof sub, &st, &ic);
        uint32_t sc = st ? state_color(st) : C_DIM, card = C_CARD, fg = C_TEXT, lab = C_DIM;
        if (th->mono && st == ST_CRIT) card = C_TEXT, fg = lab = sc = C_BG;
        panel(c, b.x, b.y, b.w, b.h, L / 4, card, st == ST_WARN || st == ST_CRIT ? sc : C_EDGE);
        if (th->mono && st == ST_WARN) rrect(c, b.x, b.y, acc * 2, b.h, acc / 2, sc);
        else if (st != ST_NONE) rrect(c, b.x, b.y + b.h / 6, acc, b.h * 2 / 3, acc / 2, sc);
        int ix = b.x + pad + acc, sw = iw + r * 4;
        int used = list_lines(NULL, 0, 0, sub, ty_T, sw, lines, lh, 0), blk = tpx * 13 / 10 + used * lh - lh / 3;
        int y = b.y + (b.h - blk) / 2 + ascent(&font_bold, tpx);
        uint32_t tc = i == cur && card == C_CARD ? C_ACCENT : fg;
        int is = icon_size(&font_bold, tpx), io = 0;
        if (text_width(&font_bold, title, tpx) + is * 5 / 4 <= iw &&
            icon(c, ic, ix, y - ascent(&font_bold, tpx) / 2 - is / 2, is, card == C_CARD ? C_ACCENT : fg, card))
            io = is * 5 / 4;
        text(c, &font_bold, ix + io, y, title, tpx, tc);
        list_lines(c, ix, y + tpx * 3 / 10 + lh, sub, ty_T, sw, lines, lh, lab);
        int cx = b.x + b.w - pad - r * 2, cy = b.y + pad + r * 2;
        if (i == cur) { disc(c, cx, cy, r * 3 / 2, fg); disc(c, cx, cy, r * 3 / 2 - 3, card); }
        disc(c, cx, cy, i == cur ? r : r * 3 / 4, sc);
        g_tiles[g_ntiles++] = b;
    }
    draw_status(c);
    draw_dots(c);
}

static int tile_hit(int x, int y) {
    for (int i = 0; i < g_ntiles; i++) {
        Box b = g_tiles[i];
        if (x >= b.x && x < b.x + b.w && y >= b.y && y < b.y + b.h) return i;
    }
    return -1;
}

/* -------------------------------------------------------------- display */

static int write_ppm(const Canvas *c, const char *path) {
    FILE *f = fopen(path, "wb");
    if (!f) return -1;
    fprintf(f, "P6\n%d %d\n255\n", c->w, c->h);
    for (int y = 0; y < c->h; y++)
        for (int x = 0; x < c->w; x++) {
            uint32_t p = c->px[y * c->stride + x];
            unsigned char rgb[3] = {p >> 16, p >> 8, p};
            fwrite(rgb, 1, 3, f);
        }
    return fclose(f);
}


#ifdef __linux__
typedef struct {
    int fd, is_drm, on;
    uint32_t fb_id, crtc, conn;
    struct drm_mode_modeinfo mode;
    uint8_t *map;
    int w, h, pitch;
} Screen;

static int open_drm(Screen *s, const char *card) {
    int fd = open(card, O_RDWR | O_CLOEXEC);
    if (fd < 0) return -1;
    struct drm_mode_card_res res = {0};
    if (ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &res) || !res.count_connectors || !res.count_crtcs) goto fail;
    uint32_t conns[16], crtcs[16], encs[16];
    if (res.count_connectors > 16 || res.count_crtcs > 16 || res.count_encoders > 16) goto fail;
    res.connector_id_ptr = (uintptr_t)conns;
    res.crtc_id_ptr = (uintptr_t)crtcs;
    res.encoder_id_ptr = (uintptr_t)encs;
    res.count_fbs = 0;
    if (ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &res)) goto fail;

    for (uint32_t i = 0; i < res.count_connectors; i++) {
        struct drm_mode_get_connector conn = {.connector_id = conns[i]};
        if (ioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, &conn) || conn.connection != 1 || !conn.count_modes) continue;
        struct drm_mode_modeinfo modes[32];
        uint32_t cencs[16];
        if (conn.count_modes > 32) conn.count_modes = 32;
        if (conn.count_encoders > 16) conn.count_encoders = 16;
        conn.modes_ptr = (uintptr_t)modes;
        conn.encoders_ptr = (uintptr_t)cencs;
        conn.count_props = 0;
        if (ioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, &conn)) continue;
        struct drm_mode_modeinfo *mode = &modes[0];
        for (uint32_t k = 0; k < conn.count_modes; k++)
            if (modes[k].type & DRM_MODE_TYPE_PREFERRED) { mode = &modes[k]; break; }

        uint32_t crtc = 0, enc_id = conn.encoder_id ? conn.encoder_id : conn.count_encoders ? cencs[0] : 0;
        struct drm_mode_get_encoder enc = {.encoder_id = enc_id};
        if (enc_id && !ioctl(fd, DRM_IOCTL_MODE_GETENCODER, &enc)) {
            crtc = enc.crtc_id;
            for (uint32_t k = 0; !crtc && k < res.count_crtcs; k++)
                if (enc.possible_crtcs & (1u << k)) crtc = crtcs[k];
        }
        if (!crtc) crtc = crtcs[0];

        struct drm_mode_create_dumb cd = {.width = mode->hdisplay, .height = mode->vdisplay, .bpp = 32};
        if (ioctl(fd, DRM_IOCTL_MODE_CREATE_DUMB, &cd)) goto fail;
        struct drm_mode_fb_cmd fb = {.width = cd.width, .height = cd.height, .pitch = cd.pitch,
                                     .bpp = 32, .depth = 24, .handle = cd.handle};
        if (ioctl(fd, DRM_IOCTL_MODE_ADDFB, &fb)) goto fail;
        struct drm_mode_map_dumb md = {.handle = cd.handle};
        if (ioctl(fd, DRM_IOCTL_MODE_MAP_DUMB, &md)) goto fail;
        s->map = mmap(NULL, cd.size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, md.offset);
        if (s->map == MAP_FAILED) goto fail;
        memset(s->map, 0, cd.size);
        struct drm_mode_crtc set = {.crtc_id = crtc, .fb_id = fb.fb_id, .set_connectors_ptr = (uintptr_t)&conns[i],
                                    .count_connectors = 1, .mode = *mode, .mode_valid = 1};
        if (ioctl(fd, DRM_IOCTL_MODE_SETCRTC, &set)) goto fail;
        s->fd = fd; s->is_drm = 1; s->on = 1; s->fb_id = fb.fb_id; s->crtc = crtc;
        s->conn = conns[i]; s->mode = *mode;
        s->w = cd.width; s->h = cd.height; s->pitch = cd.pitch;
        return 0;
    }
fail:
    close(fd);
    return -1;
}

static int open_fbdev(Screen *s, const char *path) {
    int fd = open(path, O_RDWR | O_CLOEXEC);
    if (fd < 0) return -1;
    struct fb_var_screeninfo v;
    struct fb_fix_screeninfo f;
    if (ioctl(fd, FBIOGET_VSCREENINFO, &v) || ioctl(fd, FBIOGET_FSCREENINFO, &f) || v.bits_per_pixel != 32) {
        close(fd);
        return -1;
    }
    s->map = mmap(NULL, f.smem_len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (s->map == MAP_FAILED) { close(fd); return -1; }
    s->fd = fd; s->is_drm = 0; s->on = 1; s->w = v.xres; s->h = v.yres; s->pitch = f.line_length;
    return 0;
}

/* --rotate: degrees the picture is turned clockwise on the panel; 90 and 270
 * give a landscape canvas on a portrait panel (90: the panel's right edge is
 * the top). The panel is written row by row, in its own order. */
static void present(Screen *s, const Canvas *c) {
    if (!g_rot) {
        for (int y = 0; y < c->h; y++) memcpy(s->map + (size_t)y * s->pitch, c->px + (size_t)y * c->stride, c->w * 4);
    } else {
        /* Bands of B panel rows: a quarter turn reads B canvas columns, so walk
         * the canvas row by row (B adjacent pixels each), fill the band in a
         * cached buffer, then copy it out whole. Reading one canvas column per
         * panel row missed the cache on every pixel: 6x the renderer's CPU. */
        enum { B = 32 };
        static uint32_t *band;
        if (!band && !(band = malloc((size_t)s->w * 4 * B))) return;
        const uint32_t *src = c->px;
        for (int p0 = 0; p0 < s->h; p0 += B) {
            int n = s->h - p0 < B ? s->h - p0 : B;
            if (g_rot == 180) {
                for (int k = 0; k < n; k++) {
                    const uint32_t *r = src + (size_t)(c->h - 1 - p0 - k) * c->stride;
                    for (int px = 0; px < s->w; px++) band[(size_t)k * s->w + px] = r[c->w - 1 - px];
                }
            } else {
                /* 90: panel (px, py) shows canvas (py, w-1-px); 270: (h-1-py, px). */
                for (int y = 0; y < c->h; y++) {
                    const uint32_t *r = src + (size_t)y * c->stride;
                    if (g_rot == 90) {
                        uint32_t *d = band + (s->w - 1 - y);
                        for (int k = 0; k < n; k++) d[(size_t)k * s->w] = r[p0 + k];
                    } else {
                        uint32_t *d = band + y;
                        for (int k = 0; k < n; k++) d[(size_t)k * s->w] = r[c->w - 1 - p0 - k];
                    }
                }
            }
            for (int k = 0; k < n; k++)
                memcpy(s->map + (size_t)(p0 + k) * s->pitch, band + (size_t)k * s->w, (size_t)s->w * 4);
        }
    }
    if (s->is_drm) {
        /* Command-mode panels only update when told the buffer changed. */
        struct drm_mode_fb_dirty_cmd d = {.fb_id = s->fb_id};
        ioctl(s->fd, DRM_IOCTL_MODE_DIRTYFB, &d);
    }
}

/* Turn the panel itself off (not just the backlight): a disabled CRTC lets
 * the DSI panel and display controller power down. */
static void screen_power(Screen *s, int on) {
    if (s->on == on) return;
    if (s->is_drm) {
        struct drm_mode_crtc set = {.crtc_id = s->crtc};
        if (on) {
            set.fb_id = s->fb_id; set.set_connectors_ptr = (uintptr_t)&s->conn;
            set.count_connectors = 1; set.mode = s->mode; set.mode_valid = 1;
        }
        if (ioctl(s->fd, DRM_IOCTL_MODE_SETCRTC, &set)) { perror("SETCRTC"); return; }
    } else if (ioctl(s->fd, FBIOBLANK, on ? FB_BLANK_UNBLANK : FB_BLANK_POWERDOWN)) {
        perror("FBIOBLANK"); return;
    }
    s->on = on;
}

/* Backlight via sysfs. Returns the brightness file path, or NULL. */
static char bl_path[300];
static int backlight_find(void) {
    DIR *d = opendir("/sys/class/backlight");
    struct dirent *e;
    char p[300], buf[32];
    while (d && (e = readdir(d))) {
        if (e->d_name[0] == '.') continue;
        snprintf(p, sizeof p, "/sys/class/backlight/%s/max_brightness", e->d_name);
        FILE *f = fopen(p, "r");
        if (!f) continue;
        bl_max = fgets(buf, sizeof buf, f) ? atol(buf) : 0;
        fclose(f);
        if (bl_max > 0) {
            snprintf(bl_path, sizeof bl_path, "/sys/class/backlight/%s/brightness", e->d_name);
            closedir(d);
            return 0;
        }
    }
    if (d) closedir(d);
    return -1;
}
static int backlight_get(void) {
    char buf[32];
    FILE *f = bl_path[0] ? fopen(bl_path, "r") : NULL;
    if (!f) return -1;
    long raw = fgets(buf, sizeof buf, f) ? atol(buf) : -1;
    fclose(f);
    long top = bl_top();
    if (raw < 0) return -1;
    return raw >= top ? 100 : (int)((raw * 100 + top / 2) / top);
}
static void backlight_set(int pct) {
    if (!bl_path[0] || pct < 0) return;
    long raw = bl_raw(pct);
    FILE *f = fopen(bl_path, "w");
    if (!f) { perror(bl_path); return; }
    fprintf(f, "%ld\n", raw);
    fclose(f);
}

/* Labels of crit widgets, each wrapped in \x1f and tagged with its source,
 * e.g. "\x1f0:GPU1#0\x1f\x1f0:Temp#1\x1f". */
static void crit_labels(J *root, int tag, char *out, size_t len) {
    J *ws = root ? jget(root, "widgets") : NULL;
    size_t n = 0;
    out[0] = 0;
    /* Labels can repeat (one "Temp" per GPU), so each gets its occurrence. */
    for (J *k = ws ? ws->kid : NULL; k; k = k->next) {
        if (parse_state(jstr(k, "state", "")) != ST_CRIT) continue;
        const char *l = jstr(k, "label", "");
        int nth = 0;
        for (J *q = ws->kid; q != k; q = q->next) nth += !strcmp(jstr(q, "label", ""), l);
        n += snprintf(out + n, n < len ? len - n : 0, "\x1f%d:%s#%d\x1f", tag, l, nth);
    }
    if (n >= len) out[len - 1] = 0;
}

/* Is any crit label in now missing from before? */
static int new_crit(const char *now, const char *before) {
    for (const char *p = now; (p = strchr(p, '\x1f')); ) {
        const char *e = strchr(p + 1, '\x1f');
        if (!e) break;
        int found = 0;
        for (const char *q = before; (q = strstr(q, "\x1f")) && !found; q++)
            found = !strncmp(q, p, (size_t)(e - p + 1));
        if (!found) return 1;
        p = e + 1;
    }
    return 0;
}

/* Touch: the first evdev device with INPUT_PROP_DIRECT and ABS_X/ABS_Y. The
 * struct is declared here because the UAPI one depends on the libc's time_t. */
typedef struct { unsigned long sec, usec; uint16_t type, code; int32_t value; } Ev;
static int touch_fd = -1, t_minx, t_rx = 1, t_miny, t_ry = 1;
#define BIT(a, n) ((a)[(n) / 8] >> ((n) % 8) & 1)
static int touch_open(const char *want) {
    char p[64];
    for (int i = 0; i < 32; i++) {
        if (want) { if (i) break; snprintf(p, sizeof p, "%s", want); }
        else snprintf(p, sizeof p, "/dev/input/event%d", i);
        int fd = open(p, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) continue;
        unsigned char prop[8] = {0}, abs[16] = {0};
        struct input_absinfo ax, ay;
        if (ioctl(fd, EVIOCGPROP(sizeof prop), prop) >= 0 && BIT(prop, INPUT_PROP_DIRECT) &&
            ioctl(fd, EVIOCGBIT(EV_ABS, sizeof abs), abs) >= 0 && BIT(abs, ABS_X) && BIT(abs, ABS_Y) &&
            !ioctl(fd, EVIOCGABS(ABS_X), &ax) && !ioctl(fd, EVIOCGABS(ABS_Y), &ay)) {
            int clk = CLOCK_MONOTONIC; /* event times comparable with now_ms() */
            ioctl(fd, EVIOCSCLOCKID, &clk);
            t_minx = ax.minimum; t_rx = ax.maximum - ax.minimum + 1;
            t_miny = ay.minimum; t_ry = ay.maximum - ay.minimum + 1;
            fprintf(stderr, "%s: touch %s x %d..%d y %d..%d\n", progname, p, ax.minimum, ax.maximum,
                    ay.minimum, ay.maximum);
            return touch_fd = fd;
        }
        close(fd);
    }
    return -1;
}

/* Power key: the first device with KEY_POWER. It is grabbed so a press
 * toggles the screen instead of reaching elogind, whose default is to power
 * the device off. */
static int pwr_fd = -1;
static void pwr_open(void) {
    char p[64];
    for (int i = 0; i < 32 && pwr_fd < 0; i++) {
        snprintf(p, sizeof p, "/dev/input/event%d", i);
        int fd = open(p, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) continue;
        unsigned char key[KEY_MAX / 8 + 1] = {0};
        if (ioctl(fd, EVIOCGBIT(EV_KEY, sizeof key), key) >= 0 && BIT(key, KEY_POWER)) {
            int grabbed = ioctl(fd, EVIOCGRAB, 1) == 0;
            pwr_fd = fd;
            fprintf(stderr, "%s: power key %s%s\n", progname, p, grabbed ? "" : " (not exclusive)");
        } else close(fd);
    }
}
/* Drain pending events. Returns 1 if the power key was pressed. */
static int pwr_read(void) {
    Ev ev[16];
    ssize_t n;
    int pressed = 0;
    while ((n = read(pwr_fd, ev, sizeof ev)) > 0)
        for (int i = 0; i < n / (ssize_t)sizeof *ev; i++)
            if (ev[i].type == EV_KEY && ev[i].code == KEY_POWER && ev[i].value == 1) pressed = 1;
    return pressed;
}

/* Drain pending events. Returns 0, T_TAP with the screen position where the
 * finger went down, or a swipe: mostly sideways and at least an eighth of
 * the screen wide. T_NEXT is right to left, as on a phone's home screen. */
enum { T_TAP = 1, T_NEXT, T_PREV };
static int touch_read(int sw, int sh, int *gx, int *gy) {
    static int x, y, down, was, dx, dy;
    Ev ev[32];
    int g = 0;
    ssize_t n;
    while ((n = read(touch_fd, ev, sizeof ev)) > 0)
        for (int i = 0; i < n / (ssize_t)sizeof *ev; i++) {
            Ev *e = &ev[i];
            if (e->type == EV_ABS && e->code == ABS_X) x = e->value;
            else if (e->type == EV_ABS && e->code == ABS_Y) y = e->value;
            else if (e->type == EV_KEY && e->code == BTN_TOUCH) down = e->value != 0;
            else if (e->type == EV_SYN && e->code == SYN_REPORT) {
                /* panel position, then turned like the picture (see present) */
                int pw = g_rot % 180 ? sh : sw, ph = g_rot % 180 ? sw : sh;
                int px = (int)((long long)(x - t_minx) * pw / t_rx), py = (int)((long long)(y - t_miny) * ph / t_ry);
                int sx = g_rot == 90 ? py : g_rot == 270 ? ph - 1 - py : g_rot == 180 ? pw - 1 - px : px;
                int sy = g_rot == 90 ? pw - 1 - px : g_rot == 270 ? px : g_rot == 180 ? ph - 1 - py : py;
                if (down && !was) {
                    dx = sx; dy = sy;
                } else if (!down && was) {
                    int mx = sx - dx, my = sy - dy;
                    g = abs(mx) >= sw / 8 && abs(mx) > 2 * abs(my) ? (mx < 0 ? T_NEXT : T_PREV)
                        : abs(mx) < sw / 20 && abs(my) < sw / 20 ? T_TAP : 0;
                    *gx = dx; *gy = dy;
                }
                was = down;
            }
        }
    return g;
}

static long long now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (long long)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static int tty_fd = -1;
static volatile sig_atomic_t quit;
static void on_signal(int sig) { (void)sig; quit = 1; }
#endif

/* ------------------------------------------------------------------ main */

static void usage(void) {
    fprintf(stderr,
            "usage: %s --url http://HOST:PORT/frame [--url ...] [--font-dir DIR] [--card DEV] [--fb DEV]\n"
            "          [--brightness PCT] [--backlight-power RAW:MW,...] [--theme dark|light|epaper|cyberpunk]\n"
            "          [--state FILE] [--touch DEV|none] [--min-cap PX] [--power-supply DIR] [--rotate 0|90|180|270]\n"
            "       %s --in FRAME.json [--in ...] --out SHOT.ppm [--size WxH] [--age SEC] [--font-dir DIR]\n"
            "          [--screen settings|battery|clock|grid] [--src N] [--page N] [--clock EPOCH] [--min-cap PX] [--theme NAME]\n"
            "          [--power-supply DIR] [--rotate 0|90|180|270]\n",
            progname, progname);
    exit(2);
}

int main(int argc, char **argv) {
    const char *url[MAXSRC] = {0}, *in[MAXSRC] = {0}, *out = NULL, *font_dir = "/usr/share/fonts/droid";
    int nurl = 0, nin = 0, page_arg = 0;
    const char *card = "/dev/dri/card0", *fbdev = "/dev/fb0";
    int w = 1080, h = 1920;
    long age = -1;
    const char *touch = NULL, *screen = "dashboard";
    for (int i = 1; i < argc; i += 2) {
        const char *a = argv[i], *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!v) usage();
        if (!strcmp(a, "--url")) { if (nurl == MAXSRC) usage(); url[nurl++] = v; }
        else if (!strcmp(a, "--in")) { if (nin == MAXSRC) usage(); in[nin++] = v; }
        else if (!strcmp(a, "--src")) g_src = atoi(v);
        else if (!strcmp(a, "--out")) out = v;
        else if (!strcmp(a, "--font-dir")) font_dir = v;
        else if (!strcmp(a, "--card")) card = v;
        else if (!strcmp(a, "--fb")) fbdev = v;
        else if (!strcmp(a, "--age")) age = atol(v);
        else if (!strcmp(a, "--brightness")) {
            g_bright = atoi(v);
            if (g_bright < 0 || g_bright > 100) usage();
        } else if (!strcmp(a, "--backlight-power")) {
            if (parse_power(v)) usage();
        } else if (!strcmp(a, "--theme")) {
            int t = theme_find(v);
            if (t < 0) usage();
            th = &themes[t];
        }
        else if (!strcmp(a, "--state")) state_path = v;
        else if (!strcmp(a, "--touch")) touch = v;
        else if (!strcmp(a, "--screen")) screen = v;
        else if (!strcmp(a, "--size")) { if (sscanf(v, "%dx%d", &w, &h) != 2) usage(); }
        else if (!strcmp(a, "--min-cap")) { g_cap = atoi(v); if (g_cap < 4 || g_cap > 400) usage(); }
        else if (!strcmp(a, "--page")) page_arg = atoi(v);
        else if (!strcmp(a, "--clock")) g_clock = (time_t)atoll(v); /* --in only: the time shown */
        else if (!strcmp(a, "--power-supply")) ps_dir = v;
        else if (!strcmp(a, "--rotate")) {
            g_rot = atoi(v);
            if (g_rot != 0 && g_rot != 90 && g_rot != 180 && g_rot != 270) usage();
        } else usage();
    }
    if (g_rot % 180) { int t = w; w = h; h = t; } /* host: --size is the panel's */
    char path[512];
    snprintf(path, sizeof path, "%s/DroidSans.ttf", font_dir);
    load_font(&font_regular, path);
    snprintf(path, sizeof path, "%s/DroidSans-Bold.ttf", font_dir);
    load_font(&font_bold, path);

    static char frames[MAXSRC][MAX_FRAME];
    Canvas c = {0};
    for (int k = 0; k < MAXSRC; k++) g_decks[k].npages = 1;
    g_batdeck.npages = 1;

    if (nin && out) {
        g_nsrc = nin;
        if (g_src < 0 || g_src >= nin) usage();
        for (int k = 0; k < nin; k++) {
            FILE *f = fopen(in[k], "rb");
            if (!f) die(in[k]);
            size_t n = fread(frames[k], 1, MAX_FRAME - 1, f);
            fclose(f);
            frames[k][n] = 0;
        }
        c.w = c.stride = w; c.h = h;
        c.px = malloc((size_t)w * h * 4);
        type_init(h);
        if (!g_clock) g_clock = time(NULL);
#ifdef __linux__
        wifi_read();
#endif
        static char bj[8192];
        /* A few history samples, so the sparklines have a line to draw. */
        for (long t = 0; t < 4 * BAT_STEP; t += BAT_STEP) bat_sample(t);
        bat_frame(bj, sizeof bj, 0);
        g_batdeck.page = g_decks[g_src].page = page_arg;
        for (int k = 0; k < nin; k++) /* page counts, for the dots */
            render(&c, &g_decks[k], frames[k], k == g_src ? age : -1, NULL, 1, 0);
        render(&c, &g_batdeck, bj, -1, NULL, 0, 0);
        if (!strcmp(screen, "settings")) g_view = V_SET, draw_settings(&c);
        else if (!strcmp(screen, "battery")) g_view = V_BAT, render(&c, &g_batdeck, bj, -1, NULL, 0, 1);
        else if (!strcmp(screen, "clock")) g_view = V_CLOCK, draw_clock(&c);
        else if (!strcmp(screen, "grid")) g_grid = 1, draw_grid(&c);
        else render(&c, &g_decks[g_src], frames[g_src], age, age >= 0 ? "connection refused" : NULL, 1, 1);
        if (write_ppm(&c, out)) die(out);
        return 0;
    }
#ifdef __linux__
    /* One source per --url: its poll schedule and last good frame. */
    static struct {
        Url u;
        char etag[128], crit[1024];
        long refresh, stale_after, next_poll, last_ok;
        const char *err;
    } src[MAXSRC];
    if (!nurl) usage();
    g_nsrc = nurl;
    for (int k = 0; k < nurl; k++) {
        if (parse_url(url[k], &src[k].u)) usage();
        src[k].refresh = 5, src[k].stale_after = 15, src[k].last_ok = -1;
    }
    Screen s;
    /* DRM fails while another client (e.g. a boot splash) is DRM master;
     * give it a moment before settling for fbdev. */
    int drm_ok = 0;
    for (int tries = 0; tries < 10 && !(drm_ok = !open_drm(&s, card)); tries++) sleep(1);
    if (!drm_ok && open_fbdev(&s, fbdev)) die("no usable display (DRM or fbdev)");
    /* Stop the text console from drawing over us. */
    /* Write-only is enough for the ioctl and works for members of group tty;
     * KDSETMODE itself needs CAP_SYS_TTY_CONFIG when not root. */
    if ((tty_fd = open("/dev/tty1", O_WRONLY | O_NOCTTY | O_CLOEXEC)) < 0 ||
        ioctl(tty_fd, KDSETMODE, KD_GRAPHICS))
        perror("tty1 KDSETMODE (console may draw over the dashboard)");
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    signal(SIGPIPE, SIG_IGN);
    c.w = c.stride = g_rot % 180 ? s.h : s.w; c.h = g_rot % 180 ? s.w : s.h;
    c.px = malloc((size_t)c.w * c.h * 4);
    if (!c.px) die("out of memory");
    type_init(s.h);
    if (backlight_find()) fprintf(stderr, "%s: no backlight device; brightness control off\n", progname);
    settings_load();
    if (g_bright < 0) g_bright = backlight_get();
    backlight_set(g_bright);
    if (!(touch && !strcmp(touch, "none")) && touch_open(touch) < 0)
        fprintf(stderr, "%s: no touchscreen; only the first card is shown\n", progname);
    pwr_open();
    fprintf(stderr, "%s: %dx%d via %s, polling %s", progname, c.w, c.h, s.is_drm ? "DRM" : "fbdev", url[0]);
    for (int k = 1; k < nurl; k++) fprintf(stderr, ", %s", url[k]);
    fprintf(stderr, "\n");

    const char *shown_err = (const char *)1;
    struct timespec ts;
    long shown_age = -2;
    int dirty = 1, manual_off = 0, shown_wifi = -2;
    long bat_next = 0, shown_min = -1;
    long long grid_until = 0;
    static char crit_now[1024], crit_manual[1024], bat_word[32], bat_word_shown[32];
    static char crit_bat[512], bat_json[8192], bat_shown[8192];
    bat_find();
    if (bat_dir[0]) fprintf(stderr, "%s: battery %s, charger %s\n", progname, bat_dir, chg_dir[0] ? chg_dir : "none");
    while (!quit) {
        clock_gettime(CLOCK_MONOTONIC, &ts);
        long now = ts.tv_sec;
        int gx = 0, gy = 0, g = touch_fd >= 0 ? touch_read(c.w, c.h, &gx, &gy) : 0;
        int pk = pwr_fd >= 0 ? pwr_read() : 0, sleep_now = 0;
        if (g) {
            if (!s.on) {
                /* The first touch on a dark panel only wakes it. */
                manual_off = 0;
            } else if (g != T_TAP || g_grid) {
                int was = card_index(), moved;
                if (g_grid) { /* any touch closes the overview; a tile jumps */
                    g_grid = 0, dirty = 1;
                    moved = g == T_TAP ? card_go(tile_hit(gx, gy)) : card_step(g == T_NEXT ? 1 : -1);
                } else moved = card_step(g == T_NEXT ? 1 : -1);
                if (moved && card_index() != was) {
                    dirty = 1;
                    if (g_view == V_BAT) bat_next = 0; /* fresh numbers */
                    fprintf(stderr, "%s: card %d of %d\n", progname, card_index() + 1, card_count());
                }
            } else {
                int id = g_view == V_SET ? settings_hit(gx, gy) : B_NONE;
                if (id == B_SLEEP) sleep_now = 1;
                else if (id) settings_press(id), settings_save();
                if (id == B_DIM || id == B_BRIGHT) backlight_set(g_bright);
                if (id >= B_THEME0) fprintf(stderr, "%s: theme %s\n", progname, th->name);
                if (id) dirty = 1;
                const char *tid = !id && g_view == V_DASH ? tap_hit(gx, gy) : NULL;
                if (tid) { /* GET <frame URL's directory>/tap/<id>, then poll at once */
                    Url tu = src[g_src].u;
                    char *sl = strrchr(tu.path, '/');
                    if (sl) snprintf(sl + 1, sizeof tu.path - (sl + 1 - tu.path), "tap/%s", tid);
                    static char tb[64];
                    char te[4] = "";
                    const char *e = NULL;
                    int st = sl ? http_get(&tu, te, sizeof te, tb, sizeof tb, &e) : -1;
                    fprintf(stderr, "%s: tap %s -> %d\n", progname, tid, st);
                    src[g_src].next_poll = now;
                }
                /* A tap on the dots (or just above them) opens the overview. */
                else if (!tid && gy >= c.h - (marg(&c) + foot_h()) * 3 / 2) {
                    g_grid = 1, grid_until = now_ms() + GRID_MS, dirty = 1;
                    fprintf(stderr, "%s: overview\n", progname);
                }
            }
        }
        int polled = 0;
        long min_refresh = 3600;
        for (int k = 0; k < g_nsrc; k++) {
            if (src[k].refresh < min_refresh) min_refresh = src[k].refresh;
            if (now < src[k].next_poll) continue;
            static char body[MAX_FRAME];
            const char *e = NULL;
            int st = http_get(&src[k].u, src[k].etag, sizeof src[k].etag, body, sizeof body, &e);
            polled = 1;
            if (st == 200) {
                J *root = jparse(body);
                if (root) {
                    memcpy(frames[k], body, strlen(body) + 1);
                    long r = (long)jnum(root, "refresh", 5);
                    r = r < 1 ? 1 : r > 3600 ? 3600 : r;
                    src[k].refresh = r;
                    src[k].stale_after = (long)jnum(root, "stale_after", r * 3);
                    crit_labels(root, k, src[k].crit, sizeof src[k].crit);
                    src[k].last_ok = now; src[k].err = NULL;
                    /* Off this frontend's cards, new data only matters to the dots. */
                    if (g_view == V_DASH && g_src == k && !g_grid) dirty = 1;
                    else {
                        Deck *d = &g_decks[k];
                        int was[MAXW], np = d->npages;
                        memcpy(was, d->worst, sizeof was);
                        render(&c, d, frames[k], -1, NULL, 1, 0);
                        if (np != d->npages || memcmp(was, d->worst, sizeof was)) dirty = 1;
                    }
                } else {
                    src[k].err = "bad frame"; src[k].etag[0] = 0;
                }
            } else if (st == 304) {
                src[k].last_ok = now; src[k].err = NULL;
            } else {
                src[k].err = e;
            }
            src[k].next_poll = now + src[k].refresh;
        }
        if (polled) {
            wifi_read();
            if (g_wifi != shown_wifi) dirty = 1;
            if (now >= bat_next && bat_sample(now)) {
                bat_next = now + (g_view == V_BAT ? min_refresh : BAT_IDLE_EVERY);
                bat_frame(bat_json, sizeof bat_json, (long)time(NULL));
                crit_labels(jparse(bat_json), MAXSRC, crit_bat, sizeof crit_bat);
                /* Redraw when the status bar changed, or, on the battery
                 * card, any shown value (ts aside). */
                const char *a = strchr(bat_json, ','), *b = strchr(bat_shown, ',');
                if (g_view == V_BAT && (!a || !b || strcmp(a, b))) dirty = 1;
                bat_status(bat_word, sizeof bat_word);
                if (strcmp(bat_word, bat_word_shown)) dirty = 1;
            }
            size_t cn = 0;
            crit_now[0] = 0;
            for (int k = 0; k < g_nsrc; k++)
                cn += snprintf(crit_now + cn, cn < sizeof crit_now ? sizeof crit_now - cn : 0, "%s", src[k].crit);
            if (cn < sizeof crit_now) snprintf(crit_now + cn, sizeof crit_now - cn, "%s", crit_bat);
        }
        /* Staleness of each frontend; the one shown is redrawn as it ages. */
        long age_of[MAXSRC];
        for (int k = 0; k < g_nsrc; k++)
            age_of[k] = src[k].last_ok >= 0 && now - src[k].last_ok > src[k].stale_after ? now - src[k].last_ok : -1;
        long age_now = age_of[g_src], last_ok = src[g_src].last_ok;
        const char *err = src[g_src].err;
        /* Redraw on new data, on going stale or fresh, and every 10 s while
         * stale so the age stays honest. */
        long age_bucket = age_now < 0 ? -1 : age_now / 10;
        if ((age_bucket != shown_age && g_view == V_DASH && !g_grid) || (last_ok < 0 && err != shown_err)) dirty = 1;
        /* Off on demand: the power key or "Turn off now". It stays off until a
         * touch, the power key, or a widget that newly turns crit. */
        int crit_woke = 0;
        if (pk && !s.on) {
            manual_off = 0;
        } else if (pk || sleep_now) {
            manual_off = 1;
            memcpy(crit_manual, crit_now, sizeof crit_manual);
        }
        if (manual_off && new_crit(crit_now, crit_manual)) manual_off = 0, crit_woke = 1;
        int want_on = !manual_off;
        if (g_grid && (now_ms() >= grid_until || !want_on)) g_grid = 0, dirty = 1;
        if (want_on != s.on) {
            if (want_on) {
                screen_power(&s, 1);
                backlight_set(g_bright);
                dirty = 1;
            } else {
                backlight_set(0);
                screen_power(&s, 0);
            }
            fprintf(stderr, "%s: panel %s%s\n", progname, s.on ? "on" : "off",
                    !s.on ? " (on demand)" : crit_woke ? " (new crit)" : "");
        }
        /* The clock: one redraw a minute, on the minute, while lit. */
        time_t wall = time(NULL);
        if (wall / 60 != shown_min) dirty = 1;
        if (!s.on) dirty = 0; /* keep polling so a crit frame can wake us */
        if (dirty) {
            g_clock = wall;
            /* Page counts of the other cards, for the dots. */
            if (!bat_json[0]) bat_frame(bat_json, sizeof bat_json, (long)time(NULL));
            for (int k = 0; k < g_nsrc; k++)
                if (g_view != V_DASH || k != g_src || g_grid)
                    render(&c, &g_decks[k], src[k].last_ok >= 0 ? frames[k] : NULL, age_of[k], src[k].err, 1, 0);
            if ((g_view != V_BAT || g_grid) && bat_dir[0]) render(&c, &g_batdeck, bat_json, -1, NULL, 0, 0);
            if (g_grid) draw_grid(&c);
            else if (g_view == V_SET) draw_settings(&c);
            else if (g_view == V_CLOCK) draw_clock(&c);
            else if (g_view == V_BAT) {
                memcpy(bat_shown, bat_json, sizeof bat_shown);
                render(&c, &g_batdeck, bat_json, -1, NULL, 0, 1);
            } else render(&c, &g_decks[g_src], last_ok >= 0 ? frames[g_src] : NULL, age_now, err, 1, 1);
            present(&s, &c);
            dirty = 0;
            shown_age = age_bucket;
            shown_err = err;
            shown_min = (long)(wall / 60);
            shown_wifi = g_wifi;
            bat_status(bat_word_shown, sizeof bat_word_shown);
        }
        long wake = src[0].next_poll;
        for (int k = 1; k < g_nsrc; k++)
            if (src[k].next_poll < wake) wake = src[k].next_poll;
        if (last_ok >= 0 && s.on) {
            long stale_at = last_ok + src[g_src].stale_after + 1;
            if (age_now >= 0) stale_at = now + 10 - age_now % 10;
            if (stale_at < wake) wake = stale_at;
        }
        long long wake_ms = (long long)wake * 1000;
        if (s.on) {
            struct timespec rt;
            clock_gettime(CLOCK_REALTIME, &rt);
            long long to_min = 60000 - (rt.tv_sec % 60 * 1000 + rt.tv_nsec / 1000000) + 20;
            if (now_ms() + to_min < wake_ms) wake_ms = now_ms() + to_min;
        }
        if (g_grid && grid_until < wake_ms) wake_ms = grid_until;
        long long ms = wake_ms - now_ms();
        /* Sleep until the next deadline or a touch; no periodic wakeups. */
        struct pollfd pfd[2];
        int nfd = 0;
        if (touch_fd >= 0) pfd[nfd++] = (struct pollfd){.fd = touch_fd, .events = POLLIN};
        if (pwr_fd >= 0) pfd[nfd++] = (struct pollfd){.fd = pwr_fd, .events = POLLIN};
        if (ms > 0 || nfd) poll(pfd, (unsigned)nfd, ms > 0 ? (int)ms : 0);
    }
    screen_power(&s, 1);
    backlight_set(g_bright);
    if (tty_fd >= 0) ioctl(tty_fd, KDSETMODE, KD_TEXT);
    return 0;
#else
    (void)url; (void)nurl; (void)card; (void)fbdev; (void)touch;
    fprintf(stderr, "%s: only --in/--out works on this platform\n", progname);
    return 2;
#endif
}
