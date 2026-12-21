// asdax guest agent: run commands and move files across the VM boundary.
//
//   agent vsock <port>         listen on AF_VSOCK; one process per connection
//   agent serial <device>      serve a virtio-serial port (one byte stream)
//   agent gate <port>          block in accept() on AF_VSOCK until one line arrives
//
// Several transports may be given; each but the last runs in its own process.
// The wire format is a text line followed by as many raw bytes as the line
// announces, so nothing ever needs escaping:
//
//   PING\n                                   -> PONG <version>\n
//   EXEC <root> <cwd> <cmd> <stdin> <ms>\n   -> (O <len>\n<stdout> | E <len>\n<stderr>)* RC <exit>\n
//          <root><cwd><cmd><stdin>           | ERR <len>\n<message>
//   GET <path>\n<path>                       -> FILE\n(CHUNK <len>\n<data>)*END\n
//                                             | ERR <len>\n<message>
//   PUT <path> <len> <mode>\n<path><data>    -> OK\n | ERR <len>\n<message>
//   POWEROFF\n                               -> BYE\n
//
// EXEC hands <cmd> to /bin/sh -c with PATH and HOME set, chrooted into <root>
// and with <cwd> as the working directory when they are not empty.  Its
// output is forwarded as it arrives, in frames tagged O (stdout) or E
// (stderr), so nothing is held back for the end and the agent's memory does
// not grow with what a command prints; the reader is expected to keep up.
// <ms> is the time limit (0 = none); a command that hits it is killed
// together with its whole process group and reports exit code 124.  <mode>
// is octal.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/vm_sockets.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/reboot.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define PROTOCOL 2
#define LINE_MAX 512
#define CHUNK 65536
#define PATH_MAX 4096

static int readn(int fd, void *buf, size_t n) {
    char *p = buf;
    while (n) {
        ssize_t r = read(fd, p, n);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) return -1;
        p += r;
        n -= r;
    }
    return 0;
}

static int writen(int fd, const void *buf, size_t n) {
    const char *p = buf;
    while (n) {
        ssize_t w = write(fd, p, n);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        p += w;
        n -= w;
    }
    return 0;
}

/* One line of up to LINE_MAX - 1 bytes, newline stripped. */
static int read_line(int fd, char *line) {
    size_t n = 0;
    while (readn(fd, line + n, 1) == 0) {
        if (line[n] == '\n') {
            line[n] = 0;
            return 0;
        }
        if (++n == LINE_MAX) break;
    }
    return -1;
}

/* Write one formatted line, newline included. */
static int say(int fd, const char *fmt, ...) {
    char line[LINE_MAX];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(line, sizeof line, fmt, ap);
    va_end(ap);
    if (n < 0 || (size_t)n >= sizeof line) return -1;
    return writen(fd, line, n);
}

static int fail(int fd, const char *fmt, ...) {
    char message[LINE_MAX];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(message, sizeof message, fmt, ap);
    va_end(ap);
    size_t len = strlen(message);
    return say(fd, "ERR %zu\n", len) || writen(fd, message, len) ? -1 : 0;
}

static unsigned long long now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (unsigned long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

/* The EXEC child: its own session, so the whole group can be killed. */
static void run_child(const char *root, const char *cwd, const char *cmd, int in, int out,
                      int err) {
    setsid();
    dup2(in, 0);
    dup2(out, 1);
    dup2(err, 2);
    if (*root && chroot(root)) {
        fprintf(stderr, "agent: chroot %s: %s\n", root, strerror(errno));
        _exit(126);
    }
    if (chdir(*cwd ? cwd : "/")) {
        fprintf(stderr, "agent: chdir %s: %s\n", cwd, strerror(errno));
        _exit(126);
    }
    setenv("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", 1);
    setenv("HOME", "/root", 1);
    execl("/bin/sh", "sh", "-c", cmd, (char *)0);
    fprintf(stderr, "agent: exec /bin/sh: %s\n", strerror(errno));
    _exit(127);
}

struct exec {
    size_t root, cwd, cmd, input;
    unsigned long limit_ms;
};

static int do_exec(int fd, const struct exec *e) {
    char *root = malloc(e->root + 1), *cwd = malloc(e->cwd + 1), *cmd = malloc(e->cmd + 1);
    char *input = malloc(e->input + 1);
    int po[2] = {-1, -1}, pe[2] = {-1, -1}, pi[2] = {-1, -1};
    pid_t pid = -1;
    int status = 0, code = 1, timed_out = 0, lost = 0;
    size_t sent = 0;

    if (!root || !cwd || !cmd || !input) {
        code = fail(fd, "out of memory");
        goto out;
    }
    if (readn(fd, root, e->root) || readn(fd, cwd, e->cwd) || readn(fd, cmd, e->cmd) ||
        readn(fd, input, e->input)) {
        code = -1;
        goto out;
    }
    root[e->root] = cwd[e->cwd] = cmd[e->cmd] = 0;

    /* CLOEXEC: the command must not inherit the far ends of its own pipes,
     * or a reader would never see EOF. */
    if (pipe2(po, O_CLOEXEC) || pipe2(pe, O_CLOEXEC) || (e->input && pipe2(pi, O_CLOEXEC))) {
        code = fail(fd, "pipe: %s", strerror(errno));
        goto out;
    }
    pid = fork();
    if (pid == 0) {
        int null = open("/dev/null", O_RDONLY | O_CLOEXEC);
        run_child(root, cwd, cmd, e->input ? pi[0] : null, po[1], pe[1]);
        _exit(127);
    }
    if (pid < 0) {
        code = fail(fd, "fork: %s", strerror(errno));
        goto out;
    }
    close(po[1]);
    close(pe[1]);
    if (e->input) {
        close(pi[0]);
        /* Non-blocking: a command that never reads its stdin must not
         * hold the agent inside a write while its time limit runs out. */
        fcntl(pi[1], F_SETFL, O_NONBLOCK);
    }

    /* Feed stdin and drain both pipes together: a command that writes
     * before it reads must not deadlock. */
    unsigned long long start = now_ms();
    struct pollfd fds[3] = {{e->input ? pi[1] : -1, e->input ? POLLOUT : 0, 0},
                            {po[0], POLLIN, 0},
                            {pe[0], POLLIN, 0}};
    int open_out = 1, open_err = 1;
    while (!lost && (open_out || open_err || sent < e->input)) {
        if (e->limit_ms && now_ms() - start >= e->limit_ms) {
            timed_out = 1;
            break;
        }
        int r = poll(fds, 3, 1000);
        if (r < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if ((fds[0].revents & (POLLOUT | POLLERR | POLLHUP)) && sent < e->input) {
            size_t chunk = e->input - sent;
            if (chunk > CHUNK) chunk = CHUNK;
            ssize_t w = write(fds[0].fd, input + sent, chunk);
            if (w > 0) {
                sent += w;
            } else if (w < 0 && errno != EINTR && errno != EAGAIN) {
                sent = e->input; /* nobody reads; drop the rest */
            }
            if (sent == e->input) {
                close(fds[0].fd);
                fds[0].fd = -1;
                fds[0].events = 0;
            }
        }
        for (int i = 1; i < 3; i++) {
            if (fds[i].fd < 0 || !(fds[i].revents & (POLLIN | POLLHUP | POLLERR))) continue;
            char tmp[CHUNK];
            ssize_t got = read(fds[i].fd, tmp, sizeof tmp);
            if (got > 0) {
                if (say(fd, i == 1 ? "O %zd\n" : "E %zd\n", got) || writen(fd, tmp, got)) {
                    lost = 1; /* the reader is gone: nothing more to work for */
                    break;
                }
            } else if (got == 0 || (errno != EINTR && errno != EAGAIN)) {
                close(fds[i].fd);
                fds[i].fd = -1;
                if (i == 1) open_out = 0; else open_err = 0;
            }
        }
    }
    if (timed_out || lost) {
        kill(-pid, SIGKILL);
        kill(pid, SIGKILL);
    }
    if (waitpid(pid, &status, 0) != pid) {
        status = 1 << 8;
    }
    if (lost) {
        code = -1;
        goto out;
    }
    code = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
    if (timed_out) {
        code = 124;
        static const char notice[] = "agent: timed out\n";
        if (say(fd, "E %zu\n", sizeof notice - 1) || writen(fd, notice, sizeof notice - 1)) {
            code = -1;
            goto out;
        }
    }
    code = say(fd, "RC %d\n", code) ? -1 : 0;

out:
    free(root);
    free(cwd);
    free(cmd);
    free(input);
    return code;
}

static int do_get(int fd, const char *args) {
    size_t path_len = 0;
    char *path;
    if (sscanf(args, "%zu", &path_len) != 1 || !path_len || path_len > PATH_MAX)
        return fail(fd, "bad GET");
    path = malloc(path_len + 1);
    if (!path) return fail(fd, "out of memory");
    if (readn(fd, path, path_len)) {
        free(path);
        return -1;
    }
    path[path_len] = 0;
    struct stat st;
    int f = open(path, O_RDONLY);
    if (f < 0) {
        int rc = fail(fd, "open %s: %s", path, strerror(errno));
        free(path);
        return rc;
    }
    int rc = 0;
    if (fstat(f, &st)) {
        rc = fail(fd, "stat %s: %s", path, strerror(errno));
    } else if (S_ISDIR(st.st_mode)) {
        rc = fail(fd, "%s is a directory", path);
    } else {
        rc = say(fd, "FILE\n");
    }
    while (!rc) {
        char tmp[CHUNK];
        ssize_t got = read(f, tmp, sizeof tmp);
        if (got < 0 && errno == EINTR) continue;
        if (got <= 0) {
            if (got < 0) fprintf(stderr, "agent: read %s: %s\n", path, strerror(errno));
            rc = say(fd, "END\n");
            break;
        }
        rc = say(fd, "CHUNK %zd\n", got) || writen(fd, tmp, got);
    }
    close(f);
    free(path);
    return rc;
}

static int do_put(int fd, const char *args) {
    size_t path_len = 0, len = 0;
    unsigned long mode = 0644;
    if (sscanf(args, "%zu %zu %lo", &path_len, &len, &mode) < 2 || !path_len ||
        path_len > PATH_MAX)
        return fail(fd, "bad PUT");
    char *path = malloc(path_len + 1);
    if (!path) return fail(fd, "out of memory");
    if (readn(fd, path, path_len)) {
        free(path);
        return -1;
    }
    path[path_len] = 0;
    int f = open(path, O_WRONLY | O_CREAT | O_TRUNC, mode);
    if (f < 0) {
        int rc = fail(fd, "open %s: %s", path, strerror(errno));
        free(path);
        return rc;
    }
    int rc = 0;
    while (len && !rc) {
        char tmp[CHUNK];
        size_t take = len < sizeof tmp ? len : sizeof tmp;
        if (readn(fd, tmp, take)) {
            rc = -1;
        } else if (writen(f, tmp, take)) {
            rc = fail(fd, "write %s: %s", path, strerror(errno));
        } else {
            len -= take;
        }
    }
    close(f);
    if (!rc) rc = say(fd, "OK\n");
    free(path);
    return rc;
}

/* Answer one request; 0 to keep serving the stream, -1 when it is gone. */
static int serve_one(int fd) {
    char line[LINE_MAX];
    if (read_line(fd, line)) return -1;
    char *op = strtok(line, " ");
    char *args = strtok(0, "");
    if (op && !strcmp(op, "PING")) return say(fd, "PONG %d\n", PROTOCOL);
    if (op && !strcmp(op, "POWEROFF")) {
        if (say(fd, "BYE\n")) return -1;
        sync();
        reboot(RB_POWER_OFF);
        return 0;
    }
    if (op && !strcmp(op, "EXEC")) {
        struct exec e;
        if (!args ||
            sscanf(args, "%zu %zu %zu %zu %lu", &e.root, &e.cwd, &e.cmd, &e.input, &e.limit_ms) != 5)
            return fail(fd, "bad EXEC");
        return do_exec(fd, &e);
    }
    if (op && !strcmp(op, "GET")) return args ? do_get(fd, args) : fail(fd, "bad GET");
    if (op && !strcmp(op, "PUT")) return args ? do_put(fd, args) : fail(fd, "bad PUT");
    return fail(fd, "unknown request: %s %s", op ? op : "", args ? args : "");
}

static void serve_stream(int fd) {
    while (serve_one(fd) == 0) {
    }
}

static void serve_serial(const char *device) {
    /* Each host connection is one stream: when it hangs up, open the port
     * again for the next.  With nobody connected a read returns EOF at once
     * and poll always reports HUP, so the wait for the next connection has
     * to be timed rather than driven by the port.  The port itself shows up
     * once virtio_console has probed. */
    for (;;) {
        int fd;
        while ((fd = open(device, O_RDWR | O_CLOEXEC)) < 0) sleep(1);
        serve_stream(fd);
        close(fd);
        usleep(200 * 1000);
    }
}

/* The listener only forks; the per-connection processes do the waiting. */
static void reap(int signo) {
    (void)signo;
    while (waitpid(-1, 0, WNOHANG) > 0) {
    }
}

static void serve_vsock(unsigned long port) {
    int l = socket(AF_VSOCK, SOCK_STREAM | SOCK_CLOEXEC, 0);
    struct sockaddr_vm a = {
        .svm_family = AF_VSOCK, .svm_cid = VMADDR_CID_ANY, .svm_port = port,
    };
    if (l < 0 || bind(l, (void *)&a, sizeof a) || listen(l, 16)) {
        fprintf(stderr, "agent: vsock %lu: %s\n", port, strerror(errno));
        _exit(1);
    }
    struct sigaction sa = {.sa_handler = reap, .sa_flags = SA_NOCLDSTOP};
    sigemptyset(&sa.sa_mask);
    sigaction(SIGCHLD, &sa, 0);
    for (;;) {
        int fd = accept4(l, 0, 0, SOCK_CLOEXEC);
        if (fd < 0) {
            if (errno != EINTR && errno != ECONNABORTED) perror("agent: accept");
            continue;
        }
        pid_t pid = fork();
        if (pid == 0) {
            close(l);
            signal(SIGCHLD, SIG_DFL);
            serve_stream(fd);
            _exit(0);
        }
        close(fd);
    }
}

/* Template gate for VMMs with a single serial port (Firecracker).  Listening
 * sockets survive Firecracker's snapshot/restore vsock reset, whereas an
 * established connection would be torn down on resume. */
static void gate_vsock(unsigned long port) {
    int l = socket(AF_VSOCK, SOCK_STREAM | SOCK_CLOEXEC, 0);
    struct sockaddr_vm a = {
        .svm_family = AF_VSOCK, .svm_cid = VMADDR_CID_ANY, .svm_port = port,
    };
    if (l < 0 || bind(l, (void *)&a, sizeof a) || listen(l, 1)) {
        fprintf(stderr, "agent gate: vsock %lu: %s\n", port, strerror(errno));
        _exit(1);
    }
    /* Only announce readiness once the listener is armed, so the host cannot
     * snapshot the VM before the gate socket exists. */
    if (say(STDOUT_FILENO, "AENV_TEMPLATE_READY\n")) _exit(1);
    int fd;
    do {
        fd = accept4(l, 0, 0, SOCK_CLOEXEC);
    } while (fd < 0 && (errno == EINTR || errno == ECONNABORTED));
    if (fd < 0) {
        fprintf(stderr, "agent gate: accept: %s\n", strerror(errno));
        _exit(1);
    }
    char line[LINE_MAX];
    int rc = read_line(fd, line);
    if (rc == 0 && !strncmp(line, "go ", 3) && line[3]) {
        /* Snapshot restore keeps the template VM's kernel ip= configuration;
         * hand the sandbox's own link addresses to /init. */
        int out = open("/run/asdax-net", O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
        if (out < 0 || writen(out, line + 3, strlen(line + 3)) || writen(out, "\n", 1)) {
            if (out >= 0) close(out);
            _exit(1);
        }
        close(out);
    }
    close(fd);
    close(l);
    _exit(rc < 0 ? 1 : 0);
}

static void serve(const char *transport, const char *arg) {
    char *end;
    unsigned long port;
    if (!strcmp(transport, "vsock") && (port = strtoul(arg, &end, 10)) && !*end && port < 65536)
        serve_vsock(port);
    else if (!strcmp(transport, "gate") && (port = strtoul(arg, &end, 10)) && !*end && port < 65536) {
        gate_vsock(port);
        return;
    } else if (!strcmp(transport, "serial"))
        serve_serial(arg);
    fprintf(stderr, "agent: unknown transport %s %s\n", transport, arg);
    _exit(2);
}

int main(int argc, char **argv) {
    /* program name plus transport/argument pairs */
    if (argc < 3 || argc % 2 != 1) {
        fprintf(stderr, "usage: %s vsock <port> [serial <device>]... | gate <port>\n", argv[0]);
        return 2;
    }
    signal(SIGPIPE, SIG_IGN);
    for (int i = 1; i < argc; i += 2) {
        if (i + 2 < argc && fork() != 0) continue;
        serve(argv[i], argv[i + 1]);
    }
    return 2;
}
