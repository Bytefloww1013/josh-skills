#define _DEFAULT_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

struct io_stats {
    unsigned long long rchar;
    unsigned long long wchar;
    unsigned long long syscr;
    unsigned long long self_read_bytes;
    unsigned long long self_read_calls;
};

static int read_proc_io(struct io_stats *out) {
    char buf[4096];
    int fd = open("/proc/self/io", O_RDONLY);
    if (fd < 0) {
        return -1;
    }

    size_t total = 0;
    unsigned long long calls = 0;
    while (total + 1 < sizeof(buf)) {
        ssize_t n = read(fd, buf + total, sizeof(buf) - 1 - total);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            close(fd);
            return -1;
        }
        calls++;
        if (n == 0) {
            break;
        }
        total += (size_t)n;
        /* /proc/self/io is ~150 bytes; a single read returns the whole file. */
        if (total < sizeof(buf) - 1) {
            break;
        }
    }
    close(fd);
    buf[total] = '\0';

    memset(out, 0, sizeof(*out));
    out->self_read_bytes = (unsigned long long)total;
    out->self_read_calls = calls;

    char *p = buf;
    while (*p != '\0') {
        char *nl = strchr(p, '\n');
        if (nl != NULL) {
            *nl = '\0';
        }
        if (strncmp(p, "rchar:", 6) == 0) {
            out->rchar = strtoull(p + 6, NULL, 10);
        } else if (strncmp(p, "wchar:", 6) == 0) {
            out->wchar = strtoull(p + 6, NULL, 10);
        } else if (strncmp(p, "syscr:", 6) == 0) {
            out->syscr = strtoull(p + 6, NULL, 10);
        }
        if (nl == NULL) {
            break;
        }
        p = nl + 1;
    }
    return 0;
}

static unsigned long long safe_sub(unsigned long long after, unsigned long long before) {
    return after > before ? after - before : 0ULL;
}

static int write_all(int fd, const char *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, buf + off, len - off);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        off += (size_t)n;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fputs("usage: ru <command> [args...]\n", stderr);
        return 2;
    }

    struct io_stats before;
    if (read_proc_io(&before) < 0) {
        fputs("ru: failed to read /proc/self/io before fork\n", stderr);
        return 2;
    }

    pid_t pid = fork();
    if (pid < 0) {
        fputs("ru: fork failed\n", stderr);
        return 2;
    }

    if (pid == 0) {
        if (fcntl(3, F_GETFD) != -1) {
            close(3);
        }
        execvp(argv[1], &argv[1]);
        _exit(127);
    }

    int status = 0;
    struct rusage usage;
    memset(&usage, 0, sizeof(usage));
    while (wait4(pid, &status, 0, &usage) < 0) {
        if (errno == EINTR) {
            continue;
        }
        fputs("ru: wait4 failed\n", stderr);
        return 2;
    }

    struct io_stats after;
    if (read_proc_io(&after) < 0) {
        fputs("ru: failed to read /proc/self/io after wait4\n", stderr);
        return 2;
    }

    unsigned long long utime_us =
        (unsigned long long)usage.ru_utime.tv_sec * 1000000ULL +
        (unsigned long long)usage.ru_utime.tv_usec;
    unsigned long long stime_us =
        (unsigned long long)usage.ru_stime.tv_sec * 1000000ULL +
        (unsigned long long)usage.ru_stime.tv_usec;
    unsigned long long maxrss_kb =
        usage.ru_maxrss > 0 ? (unsigned long long)usage.ru_maxrss : 0ULL;

    unsigned long long rchar = safe_sub(
        safe_sub(after.rchar, before.rchar), before.self_read_bytes);
    unsigned long long wchar = safe_sub(after.wchar, before.wchar);
    unsigned long long syscr = safe_sub(
        safe_sub(after.syscr, before.syscr), before.self_read_calls);

    int exit_code = 1;
    if (WIFEXITED(status)) {
        exit_code = WEXITSTATUS(status);
    } else if (WIFSIGNALED(status)) {
        exit_code = 128 + WTERMSIG(status);
    }

    if (fcntl(3, F_GETFD) != -1) {
        char line[256];
        int len = snprintf(
            line,
            sizeof(line),
            "%llu %llu %llu %llu %llu %llu %d\n",
            utime_us,
            stime_us,
            maxrss_kb,
            rchar,
            wchar,
            syscr,
            exit_code);
        if (len < 0 || (size_t)len >= sizeof(line)) {
            fputs("ru: failed to format metrics line\n", stderr);
            return 2;
        }
        if (write_all(3, line, (size_t)len) < 0) {
            fputs("ru: failed to write metrics to fd 3\n", stderr);
            return 2;
        }
    }

    return exit_code;
}
