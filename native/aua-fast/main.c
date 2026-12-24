/*
 * aua-fast — tiny AOT client for the aua warm daemon.
 *
 * Speaks the same newline-delimited JSON protocol as DaemonClient
 * (see src/android_ui_analyser/daemon.py). Avoids Python import + typer
 * startup (~300–500 ms) when a daemon is already listening.
 *
 * Usage (mirrors a subset of `aua`):
 *   aua-fast ping
 *   aua-fast analyze
 *   aua-fast has "Sign in"
 *   aua-fast tap 4
 *   aua-fast key back
 *   aua-fast input 2 "hello"
 *   aua-fast swipe up
 *   aua-fast devices
 *
 * If the daemon socket is down, exec's the real `aua` on PATH (full CLI).
 * Override socket: AUA_DAEMON_SOCKET=/path/to/daemon.sock
 */

#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <limits.h>
#include <signal.h>
#include <sys/time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include <sys/socket.h>
#include <sys/un.h>

#define DEFAULT_SOCK "~/.cache/android-ui-analyser/daemon.sock"
#define BUF_CAP (32u << 20) /* Limit a single reply, not the initial allocation. */

static void die(const char *msg) {
    fprintf(stderr, "aua-fast: %s\n", msg);
    exit(2);
}

static char *expand_home(const char *path) {
    if (path[0] != '~') {
        return strdup(path);
    }
    const char *home = getenv("HOME");
    if (!home) {
        home = "";
    }
    size_t n = strlen(home) + strlen(path); /* path includes '~' */
    char *out = malloc(n + 1);
    if (!out) {
        die("oom");
    }
    snprintf(out, n + 1, "%s%s", home, path + 1);
    return out;
}

static char *default_socket_path(void) {
    const char *env = getenv("AUA_DAEMON_SOCKET");
    if (env && env[0]) {
        return expand_home(env);
    }
    return expand_home(DEFAULT_SOCK);
}

/* JSON string escape into dst (capacity dst_cap). Returns 0 on success. */
static int json_escape(char *dst, size_t dst_cap, const char *src) {
    size_t j = 0;
    if (j + 1 >= dst_cap) {
        return -1;
    }
    dst[j++] = '"';
    for (const unsigned char *p = (const unsigned char *)src; *p; p++) {
        const char *esc = NULL;
        char tmp[7];
        switch (*p) {
            case '"':
                esc = "\\\"";
                break;
            case '\\':
                esc = "\\\\";
                break;
            case '\n':
                esc = "\\n";
                break;
            case '\r':
                esc = "\\r";
                break;
            case '\t':
                esc = "\\t";
                break;
            default:
                if (*p < 0x20) {
                    snprintf(tmp, sizeof(tmp), "\\u%04x", *p);
                    esc = tmp;
                }
                break;
        }
        if (esc) {
            size_t el = strlen(esc);
            if (j + el + 1 >= dst_cap) {
                return -1;
            }
            memcpy(dst + j, esc, el);
            j += el;
        } else {
            if (j + 2 >= dst_cap) {
                return -1;
            }
            dst[j++] = (char)*p;
        }
    }
    if (j + 1 >= dst_cap) {
        return -1;
    }
    dst[j++] = '"';
    dst[j] = '\0';
    return 0;
}

static int daemon_call(const char *sock_path, const char *request, char **response_out) {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        return -1;
    }
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(sock_path) >= sizeof(addr.sun_path)) {
        close(fd);
        die("socket path is too long");
    }
    strncpy(addr.sun_path, sock_path, sizeof(addr.sun_path) - 1);
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        close(fd);
        return -1;
    }

    /* Once connected, any failure may follow a completed action. Never start a
     * second client to guess whether the first click took effect. */
    struct timeval limit = {.tv_sec = 120};
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &limit, sizeof(limit)) < 0 ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &limit, sizeof(limit)) < 0) {
        close(fd);
        return -2;
    }
    size_t len = strlen(request);
    char *payload = malloc(len + 2);
    if (!payload) die("oom");
    memcpy(payload, request, len);
    payload[len] = '\n';
    for (size_t pos = 0; pos <= len;) {
        ssize_t w = write(fd, payload + pos, len + 1 - pos);
        if (w < 0 && errno == EINTR) continue;
        if (w <= 0) {
            free(payload);
            close(fd);
            return -2;
        }
        pos += (size_t)w;
    }
    free(payload);

    size_t n = 0, cap = 8192;
    char *buf = malloc(cap);
    if (!buf) die("oom");
    for (;;) {
        if (n == cap) {
            if (cap == BUF_CAP) break;
            cap *= 2;
            char *larger = realloc(buf, cap);
            if (!larger) die("oom");
            buf = larger;
        }
        ssize_t count = read(fd, buf + n, cap - n);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0 || memchr(buf + n, '\0', (size_t)count)) break;
        char *end = memchr(buf + n, '\n', (size_t)count);
        if (end) {
            *end = '\0';
            close(fd);
            *response_out = buf;
            return 0;
        }
        n += (size_t)count;
    }
    free(buf);
    close(fd);
    return -2;
}

/* Walk a daemon-produced JSON object at one level only. A nested check's
 * "ok":false must not override dispatch, nor can text supply a result key. */
static const char *spaces(const char *p) {
    return p + strspn(p, " \t\r\n");
}

static const char *string_end(const char *p) {
    for (++p; *p; ++p) {
        if (*p == '"') return p + 1;
        if (*p == '\\' && p[1]) ++p;
    }
    return NULL;
}

static const char *value_end(const char *p) {
    if (*p == '"') return string_end(p);
    if (*p != '[' && *p != '{') {
        size_t n = strcspn(p, " \t\r\n,]}");
        return n ? p + n : NULL;
    }
    unsigned depth = 1;
    for (++p; *p; ++p) {
        if (*p == '"') {
            p = string_end(p);
            if (!p) return NULL;
            --p;
        } else if (*p == '[' || *p == '{') {
            ++depth;
        } else if ((*p == ']' || *p == '}') && --depth == 0) {
            return p + 1;
        }
    }
    return NULL;
}

static const char *field(const char *json, const char *name) {
    if (!json) return NULL;
    const char *p = spaces(json);
    if (*p != '{') return NULL;
    p = spaces(p + 1);
    while (*p == '"') {
        const char *end = string_end(p);
        if (!end) return NULL;
        int matches = (size_t)(end - p - 2) == strlen(name) &&
                      !memcmp(p + 1, name, strlen(name));
        p = spaces(end);
        if (*p != ':') return NULL;
        p = spaces(p + 1);
        if (matches) return p;
        p = value_end(p);
        if (!p) return NULL;
        p = spaces(p);
        if (*p != ',') return NULL;
        p = spaces(p + 1);
    }
    return NULL;
}

static int flag(const char *obj, const char *key, const char *value) {
    const char *p = field(obj, key);
    size_t n = strlen(value);
    return p && !strncmp(p, value, n) && strchr(" \t\r\n,}", p[n]);
}

static int exit_code_for_error(const char *resp) {
    const char *error = field(resp, "error");
    if (flag(error, "code", "\"usage\"")) return 2;
    if (flag(error, "code", "\"device\"") || flag(error, "code", "\"wait_timeout\"")) return 3;
    const char *code = field(error, "code");
    if (code && !strncmp(code, "\"provider", 9)) return 4;
    if (flag(error, "code", "\"config\"")) return 5;
    if (flag(error, "code", "\"selector_not_found\"")) return 6;
    if (flag(error, "code", "\"selector_ambiguous\"")) return 7;
    if (flag(error, "code", "\"expectation_failed\"")) return 8;
    return 1;
}

static void fallback_exec_aua(int argc, char **argv) {
    const char *strict = getenv("AUA_FAST_REQUIRE_DAEMON");
    if (strict && !strcmp(strict, "1"))
        die("no warm route for this command; no action sent, check this session or use the full CLI");
    /* Rebuild argv with program name "aua". */
    char **nargv = calloc((size_t)argc + 1, sizeof(char *));
    if (!nargv) {
        die("oom");
    }
    nargv[0] = "aua";
    for (int i = 1; i < argc; i++) {
        nargv[i] = argv[i];
    }
    if (argc > 1) {
        const char *aliases[] = {"tap", "click", "input", "key", "scroll", "swipe", "wait"};
        for (size_t i = 0; i < sizeof(aliases) / sizeof(*aliases); ++i) {
            if (!strcmp(argv[1], aliases[i])) {
                nargv[1] = malloc(32);
                if (!nargv[1]) die("oom");
                snprintf(nargv[1], 32, "%s-and-analyze", argv[1]);
                break;
            }
        }
    }
    execvp("aua", nargv);
    fprintf(stderr, "aua-fast: daemon down and `aua` not on PATH (%s)\n", strerror(errno));
    exit(3);
}

static int streq(const char *a, const char *b) {
    return a && b && strcmp(a, b) == 0;
}

/* Parse only complete, unambiguous forms. Unknown options go to the CLI
 * before connecting. Never drop a bound, assertion or gesture target. */
static int decimal_arg(const char *s, long *out) {
    if (!*s || strspn(s, "0123456789") != strlen(s)) return -1;
    errno = 0;
    *out = strtol(s, NULL, 10);
    return errno || *out > INT_MAX ? -1 : 0;
}

static int action_target(const char *id, int scroll, char *target, size_t cap) {
    int n;
    if (!strncmp(id, "el:", 3) && id[3]) {
        char handle[192];
        if (json_escape(handle, sizeof(handle), id) != 0) return -1;
        n = snprintf(target, cap, "\"selector\":{\"key\":%s},", handle);
    } else {
        long ordinal;
        if (decimal_arg(id, &ordinal)) return -1;
        n = snprintf(target, cap, "\"%s\":%ld,", scroll ? "from_id" : "element_id", ordinal);
    }
    return n >= 0 && (size_t)n < cap ? 0 : -1;
}

static int build_action(int argc, char **argv, char *buf, size_t cap) {
    const char *name = argv[1], *cmd = NULL;
    if (streq(name, "tap") || streq(name, "tap-and-analyze") ||
        streq(name, "click") || streq(name, "click-and-analyze")) cmd = "tap";
    else if (streq(name, "input") || streq(name, "input-and-analyze")) cmd = "input";
    else if (streq(name, "key") || streq(name, "key-and-analyze")) cmd = "key";
    else if (streq(name, "scroll") || streq(name, "scroll-and-analyze")) cmd = "scroll";
    else if (streq(name, "select-option")) cmd = "select_option";
    else return -1;
    int input = streq(cmd, "input"), scroll = streq(cmd, "scroll");
    int select_option = streq(cmd, "select_option");
    const char *choice = NULL, *choice_key = NULL;
    int first_flag = input ? 4 : 3;
    if (argc < first_flag || (input && argv[3][0] == '-')) return -1;
    const char *anchor = NULL, *until = NULL;
    long timeout = 0, poll = 0;
    for (int i = first_flag; i < argc; i += 2) {
        if (i + 1 >= argc) return -1;
        const char *flag_name = argv[i], *value = argv[i + 1];
        if (streq(flag_name, "--from") && scroll && !anchor) anchor = value;
        else if (select_option && !choice && (streq(flag_name, "--value") || streq(flag_name, "--label"))) {
            if (!strncmp(value, "--", 2)) return -1;
            choice_key = flag_name + 2;
            choice = value;
        }
        else if (streq(flag_name, "--until") && !until) until = value;
        else if (streq(flag_name, "--until-timeout") && !timeout) {
            if (decimal_arg(value, &timeout) || !timeout) return -1;
        } else if (streq(flag_name, "--until-poll") && !poll) {
            if (decimal_arg(value, &poll) || !poll) return -1;
        } else return -1;
    }
    if ((!until && (timeout || poll)) || (select_option && !choice)) return -1;

    char target[256] = "", esc[4096], extra[4200] = "", verify[4300] = "";
    if (streq(cmd, "tap") || input || select_option) anchor = argv[2];
    if (anchor && action_target(anchor, scroll, target, sizeof(target))) return -1;
    if (!streq(cmd, "tap")) {
        const char *key = choice_key ? choice_key : input ? "text" : scroll ? "direction" : "name";
        if (json_escape(esc, sizeof(esc), choice ? choice : argv[input ? 3 : 2]) != 0) return -1;
        int n = snprintf(extra, sizeof(extra), "\"%s\":%s,", key, esc);
        if (n < 0 || (size_t)n >= sizeof(extra)) return -1;
    }
    if (until) {
        /* An older daemon cannot silently ignore the predicate and run a bare click. */
        if (json_escape(esc, sizeof(esc), until) != 0) return -1;
        int n = snprintf(verify, sizeof(verify),
            ",\"until\":%s,\"until_timeout\":%ld,\"until_poll\":%ld,\"decorate_response\":true",
            esc, timeout ? timeout : 30000L, poll ? poll : 500L);
        if (n < 0 || (size_t)n >= sizeof(verify)) return -1;
    }
    int n = snprintf(buf, cap, "{\"cmd\":\"%s%s\",\"args\":{%s%s\"observe\":true}%s}",
                     until ? "verify_" : "", cmd, target, extra, verify);
    return n >= 0 && (size_t)n < cap ? 0 : -1;
}

/* Build daemon request JSON into buf. Returns 0 on success. */
static int build_request(int argc, char **argv, char *buf, size_t cap) {
    if (argc < 2) {
        return -1;
    }
    const char *cmd = argv[1];
    char esc[4096];
    /* Do not silently discard a selector, an assertion, or a CLI option. */
    if (argc > 2 && argv[2][0] == '-' &&
        !(argc == 4 && streq(cmd, "wait") && streq(argv[2], "--for"))) return -1;

    if (argc == 2 && streq(cmd, "ping")) {
        snprintf(buf, cap, "{\"cmd\":\"ping\",\"args\":{}}");
        return 0;
    }
    if (argc == 2 && (streq(cmd, "analyze") || streq(cmd, "devices") || streq(cmd, "list_devices"))) {
        const char *dcmd = streq(cmd, "devices") ? "list_devices" : cmd;
        if (streq(dcmd, "analyze")) {
            snprintf(buf, cap, "{\"cmd\":\"analyze\",\"args\":{\"source\":\"auto\",\"record\":true}}");
        } else {
            snprintf(buf, cap, "{\"cmd\":\"%s\",\"args\":{}}", dcmd);
        }
        return 0;
    }
    if (streq(cmd, "has") && argc == 3) {
        if (json_escape(esc, sizeof(esc), argv[2]) != 0) {
            return -1;
        }
        snprintf(buf, cap, "{\"cmd\":\"has\",\"args\":{\"text\":%s}}", esc);
        return 0;
    }
    if (argc == 3) {
        /* Desktop commands that take one name: a place, a menu path or a window title. */
        static const char *const one[][3] = {
            {"open", "open_link", "uri"}, {"open-and-analyze", "open_link", "uri"},
            {"menu", "menu", "path"}, {"menu-and-analyze", "menu", "path"},
            {"window", "app_window", "title"},
        };
        for (size_t i = 0; i < sizeof(one) / sizeof(one[0]); i++) {
            if (!streq(cmd, one[i][0])) continue;
            if (json_escape(esc, sizeof(esc), argv[2]) != 0) return -1;
            int n = snprintf(buf, cap, "{\"cmd\":\"%s\",\"args\":{\"%s\":%s,\"observe\":true}}",
                             one[i][1], one[i][2], esc);
            return n >= 0 && (size_t)n < cap ? 0 : -1;
        }
    }
    if (streq(cmd, "swipe") && argc == 3) {
        if (json_escape(esc, sizeof(esc), argv[2]) != 0) {
            return -1;
        }
        snprintf(
            buf,
            cap,
            "{\"cmd\":\"swipe\",\"args\":{\"direction\":%s,\"observe\":true,\"verify\":false}}",
            esc
        );
        return 0;
    }
    if (streq(cmd, "wait") && (argc == 3 || (argc == 4 && streq(argv[2], "--for")))) {
        /* aua-fast wait <text>  OR  aua-fast wait --for <text> */
        const char *text = argv[2];
        if (streq(argv[2], "--for") && argc >= 4) {
            text = argv[3];
        }
        if (json_escape(esc, sizeof(esc), text) != 0) {
            return -1;
        }
        snprintf(buf, cap, "{\"cmd\":\"wait\",\"args\":{\"for_\":%s,\"observe\":false}}", esc);
        return 0;
    }
    return build_action(argc, argv, buf, cap);
}

int main(int argc, char **argv) {
    if (argc < 2 || streq(argv[1], "-h") || streq(argv[1], "--help")) {
        fprintf(
            stderr,
            "aua-fast — fast daemon client (no Python import)\n"
            "  aua-fast ping|analyze|devices|has <text>|tap <id>|key <name>|\n"
            "           input <id> <text>|swipe <dir>|wait [--for] <text>\n"
            "  select-option <id> (--label <label>|--value <value>) [--until <terms>]\n"
            "  tap|click|input|key|scroll [--from id (scroll)] --until <terms>\n"
            "  [--until-timeout ms] [--until-poll ms]. AUA_FAST_COMPACT=1 for brief replies.\n"
            "Falls back to `aua` on PATH when the daemon is down.\n"
            "Socket: $AUA_DAEMON_SOCKET or %s\n",
            DEFAULT_SOCK
        );
        return argc < 2 ? 2 : 0;
    }

    char req[16384];
    /* A web session uses a target-specific socket. Never guess the host's default
     * socket when asked to drive a web session without an explicit route. */
    const char *selected_socket = getenv("AUA_DAEMON_SOCKET");
    if ((!selected_socket || !*selected_socket) &&
        (streq(getenv("AUA_PLATFORM"), "web") || streq(getenv("AUA_DEVICE__PLATFORM"), "web")))
        fallback_exec_aua(argc, argv);
    if (build_request(argc, argv, req, sizeof(req)) != 0) {
        /* Unknown shape — let the full CLI handle flags / rare commands. */
        fallback_exec_aua(argc, argv);
    }

    if (streq(getenv("AUA_FAST_COMPACT"), "1")) {
        const char suffix[] = ",\"compact\":true}";
        size_t n = strlen(req);
        if (!n || req[n - 1] != '}' || n - 1 + sizeof(suffix) > sizeof(req))
            die("request is too large");
        memcpy(req + n - 1, suffix, sizeof(suffix));
    }
    char *sock = default_socket_path();
    char *resp = NULL;
    void (*old_pipe)(int) = signal(SIGPIPE, SIG_IGN);
    int status = daemon_call(sock, req, &resp);
    free(sock);
    if (status == -1) {
        if (old_pipe != SIG_ERR) signal(SIGPIPE, old_pipe);
        fallback_exec_aua(argc, argv);
    }
    const char *end = resp ? value_end(spaces(resp)) : NULL;
    if (status || !end || *spaces(end) || *spaces(resp) != '{' || end[-1] != '}') {
        free(resp);
        die("daemon reply incomplete; outcome unknown, inspect state before retrying");
    }
    if (!flag(resp, "ok", "true")) {
        fprintf(stderr, "%s\n", resp);
        int code = exit_code_for_error(resp);
        free(resp);
        return code;
    }
    const char *result = field(resp, "result");
    const char *stop = result ? value_end(result) : NULL;
    if (!stop) {
        free(resp);
        die("daemon result missing; inspect state before retrying");
    }
    int has_miss = streq(argv[1], "has") && flag(result, "found", "false");
    int scroll_miss = (streq(argv[1], "scroll") || streq(argv[1], "scroll-and-analyze"))
                      && flag(result, "ok", "false");
    fwrite(result, 1, (size_t)(stop - result), stdout);
    fputc('\n', stdout);
    free(resp);
    return scroll_miss ? 6 : has_miss ? 1 : 0;
}
