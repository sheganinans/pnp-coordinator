#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <linux/openat2.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

/* The BEAM port's stdin is a liveness channel, never forwarded to the sandbox.
 * The child is the foreground bwrap launcher; bwrap's death signal kills its
 * PID namespace init (and hence all descendants, including detached jobs). */
static volatile sig_atomic_t interrupted;
static unsigned char *output;
static size_t used, capacity;
static uint64_t peak;
static int64_t deadline;
static rlim_t address_limit;

static int64_t now_ms(void) {
    struct timespec time;
    if (clock_gettime(CLOCK_MONOTONIC, &time) < 0) abort();
    return (int64_t)time.tv_sec * 1000 + time.tv_nsec / 1000000;
}

static void on_signal(int signal_number) {
    interrupted = signal_number;
}

static void note(const char *text) {
    size_t n = strlen(text);
    if (n > capacity - used) n = capacity - used;
    memcpy(output + used, text, n);
    used += n;
}

static int write_all(int fd, const void *buf, size_t size) {
    const char *p = buf;
    while (size) {
        ssize_t n = write(fd, p, size);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        p += n;
        size -= (size_t)n;
    }
    return 0;
}

#include "proof_sandbox_capture.h"

static int set_limit(int resource, rlim_t ceiling) {
    struct rlimit limit;
    if (getrlimit(resource, &limit) < 0) return -1;
    if (ceiling < limit.rlim_max) limit.rlim_max = ceiling;
    if (limit.rlim_cur > limit.rlim_max) limit.rlim_cur = limit.rlim_max;
    return setrlimit(resource, &limit);
}

/* Status from the resource supervisor is kept separate from command exit codes. */
enum { COMMAND, SETUP, DEADLINE, OUTPUT_LIMIT, CANCELLED };
struct result { unsigned reason, code; };

static void track_peak(const struct rusage *usage) {
    if ((uint64_t)usage->ru_maxrss > peak) peak = (uint64_t)usage->ru_maxrss;
}

static int cancellation_requested(void) {
    if (interrupted) return 1;
    struct pollfd control = {STDIN_FILENO, POLLIN, 0};
    return poll(&control, 1, 0) > 0 && control.revents;
}

static struct result liveness(void) {
    if (interrupted) return (struct result){CANCELLED, 130};
    if (now_ms() >= deadline) return (struct result){DEADLINE, 124};
    struct pollfd control = {STDIN_FILENO, POLLIN, 0};
    if (poll(&control, 1, 0) > 0 && control.revents)
        return (struct result){CANCELLED, 130};
    return (struct result){COMMAND, 0};
}

static struct result supervise(char *const argv[], struct capture *capture) {
    struct result result = liveness();
    if (result.reason != COMMAND) return result;
    int pipe_fds[2];
    if (pipe2(pipe_fds, O_CLOEXEC) < 0) {
        if (!capture) goto fault;
        capture->supervisor_fault = "could not open command output pipe";
        capture->supervisor_errno = errno;
        return (struct result){SETUP, 126};
    }
    pid_t parent = getpid(), child = fork();
    if (child < 0) {
        int error = errno;
        close(pipe_fds[0]);
        close(pipe_fds[1]);
        if (capture) {
            capture->supervisor_fault = "could not fork Bubblewrap";
            capture->supervisor_errno = error;
        }
        goto fault;
    }
    if (!child) {
        /* Cover abrupt driver death as well as orderly Port EOF cancellation. */
        if (prctl(PR_SET_PDEATHSIG, SIGKILL) < 0 || getppid() != parent) _exit(126);
        int null = open("/dev/null", O_RDONLY | O_CLOEXEC);
        if (null < 0 || dup2(null, STDIN_FILENO) < 0 ||
            dup2(pipe_fds[1], STDOUT_FILENO) < 0 || dup2(pipe_fds[1], STDERR_FILENO) < 0)
            _exit(126);
        close(null);
        close(pipe_fds[0]);
        close(pipe_fds[1]);
        if (prctl(PR_SET_NO_NEW_PRIVS, 1L, 0L, 0L, 0L) < 0 ||
            close_range(3, UINT_MAX, CLOSE_RANGE_CLOEXEC) < 0) _exit(126);
        /* NPROC is a per-real-UID ceiling, not a namespace or aggregate RAM limit. */
        if (set_limit(RLIMIT_AS, address_limit) || set_limit(RLIMIT_CORE, 0) ||
            set_limit(RLIMIT_NPROC, 2048) || set_limit(RLIMIT_FSIZE, 64 * 1024 * 1024)) {
            dprintf(STDERR_FILENO, "sandbox: failed to install resource limits\n");
            _exit(126);
        }
        char *const env[] = {NULL};
        execve(argv[0], argv, env);
        dprintf(STDERR_FILENO, "sandbox: could not exec Bubblewrap: %s\n", strerror(errno));
        _exit(126);
    }
    close(pipe_fds[1]);
    int source = pipe_fds[0], status = 0;
    int reaped = 0;
    unsigned char chunk[32 * 1024];
    for (;;) {
        result = liveness();
        if (result.reason != COMMAND) break;
        struct rusage usage;
        if (!reaped) {
            pid_t waited = wait4(child, &status, WNOHANG, &usage);
            if (waited == child) {
                reaped = 1;
                track_peak(&usage);
            } else if (capture && waited < 0 && errno != EINTR) {
                capture->supervisor_fault = "could not wait for Bubblewrap";
                capture->supervisor_errno = errno;
                result = (struct result){SETUP, 126};
                break;
            }
        }
        if (reaped && source < 0) {
            result.code = WIFEXITED(status) ? (unsigned)WEXITSTATUS(status) :
                          WIFSIGNALED(status) ? 128u + (unsigned)WTERMSIG(status) : 126u;
            break;
        }
        struct pollfd watches[] = {{STDIN_FILENO, POLLIN, 0}, {source, POLLIN, 0}};
        int64_t left = deadline - now_ms();
        int wait_ms = left > 50 ? 50 : left > 0 ? (int)left : 0;
        if (poll(watches, 2, wait_ms) < 0) {
            if (errno == EINTR) continue;
            if (capture) {
                capture->supervisor_fault = "could not poll command output pipe";
                capture->supervisor_errno = errno;
            }
            result = (struct result){SETUP, 126};
            break;
        }
        if (watches[0].revents) {
            result = (struct result){CANCELLED, 130};
            break;
        }
        if (watches[1].revents) {
            unsigned char overflow;
            void *dst = capture ? chunk : used == capacity ? &overflow : output + used;
            size_t want = capture ? sizeof(chunk) : used == capacity ? 1 : capacity - used;
            ssize_t n = read(source, dst, want);
            if (n == 0) {
                close(source);
                source = -1;
            } else if (n > 0) {
                if (capture) {
                    cap_add(capture, chunk, (size_t)n);
                    continue;
                }
                if (used == capacity) {
                    result = (struct result){OUTPUT_LIMIT, 125};
                    break;
                }
                used += (size_t)n;
            } else if (errno != EINTR && errno != EAGAIN) {
                if (capture) {
                    capture->supervisor_fault = "could not read command output pipe";
                    capture->supervisor_errno = errno;
                }
                result = (struct result){SETUP, 126};
                break;
            }
        }
    }
    if (source >= 0) close(source);
    if (!reaped) (void)kill(child, SIGKILL);
    /* Reap orphaned launchers as well as the original child, and do not enter
     * a checker namespace until all processes from the build namespace died. */
    for (;;) {
        struct rusage usage;
        pid_t pid = wait4(-1, &status, 0, &usage);
        if (pid > 0) track_peak(&usage);
        else if (errno != EINTR) break;
    }
    return result;
fault:
    if (!capture) note("sandbox: could not start Bubblewrap supervisor\n");
    return (struct result){SETUP, 126};
}

/* Freeze a regular file beneath the caller's directory without following even
 * a parent symlink, or blocking on a FIFO in a malformed candidate directory. */
static int freeze(int dir, const char *file, const char *dest) {
    struct open_how how = {
        .flags = O_RDONLY | O_CLOEXEC | O_NONBLOCK,
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS,
    };
    int input = (int)syscall(SYS_openat2, dir, file, &how, sizeof(how));
    if (input < 0) return -1;
    struct stat info;
    int copy = -1, status = -1;
    const size_t max_source = 4 * 1024 * 1024;
    if (fstat(input, &info) < 0 || !S_ISREG(info.st_mode) || info.st_size < 0 ||
        (uint64_t)info.st_size > max_source) goto done;
    copy = open(dest, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0400);
    if (copy < 0) goto done;
    size_t written = 0;
    for (;;) {
        char buffer[16384];
        ssize_t n = read(input, buffer, sizeof(buffer));
        if (n == 0) { status = 0; break; }
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 || (size_t)n > max_source - written || write_all(copy, buffer, (size_t)n) < 0)
            break;
        written += (size_t)n;
    }
done:
    close(input);
    if (copy >= 0 && close(copy) < 0) status = -1;
    return status;
}

/* The only host writes from the compiler namespace are into these fixed
 * regular-file mounts. All other build outputs live in its bounded tmpfs. */
static const char *const stage_files[] = {
    "source.lean", "statement.txt", "result.olean", "result.olean.server",
    "result.olean.private"
};

static int make_export(const char *path) {
    int fd = open(path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    return fd < 0 ? -1 : close(fd);
}

static int format_path(char target[PATH_MAX], const char *base, const char *name) {
    int n = snprintf(target, PATH_MAX, "%s/%s", base, name);
    return n >= 0 && n < PATH_MAX ? 0 : -1;
}

static int regular_output(const char *path, int required) {
    struct stat info;
    if (lstat(path, &info) < 0 || !S_ISREG(info.st_mode) || info.st_nlink != 1 ||
        info.st_size > 64 * 1024 * 1024) return 0;
    if (info.st_size > 0) return chmod(path, 0400) == 0;
    return !required && unlink(path) == 0;
}

/* Fixed token substitutions only in the trusted Verify mount plan; normal run
 * argv is never rewritten. The checker mounts only the named regular outputs,
 * not the build output directory or the original scratch. */
static void substitute(char *argv[], char *source, char *statement,
                       char *olean, char *server, char *priv) {
    for (; *argv; argv++) {
        if (!strcmp(*argv, "@source")) *argv = source;
        else if (!strcmp(*argv, "@statement")) *argv = statement;
        else if (!strcmp(*argv, "@olean")) *argv = olean;
        else if (!strcmp(*argv, "@server")) *argv = server;
        else if (!strcmp(*argv, "@private")) *argv = priv;
    }
}

static struct result verify(const char *scratch, const char *file, const char *statement,
                            char *build[], char *checker[], unsigned *phase, size_t *split) {
    struct result result = {SETUP, 126};
    int dir = open(scratch, O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    char stage[PATH_MAX], source[PATH_MAX], stmt[PATH_MAX];
    char olean[PATH_MAX], server[PATH_MAX], priv[PATH_MAX];
    if (dir < 0) goto fault;
    if (format_path(stage, scratch, ".verify.XXXXXX") || !mkdtemp(stage)) goto done;
    if (format_path(source, stage, stage_files[0]) || format_path(stmt, stage, stage_files[1]) ||
        format_path(olean, stage, stage_files[2]) || format_path(server, stage, stage_files[3]) ||
        format_path(priv, stage, stage_files[4]) || freeze(dir, file, source) ||
        make_export(olean) || make_export(server) || make_export(priv)) goto cleanup;
    int fd = open(stmt, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0400);
    if (fd < 0) goto cleanup;
    int wrote = write_all(fd, statement, strlen(statement));
    if (close(fd) < 0 || wrote < 0) goto cleanup;
    substitute(build, source, stmt, olean, server, priv);
    substitute(checker, source, stmt, olean, server, priv);
    *phase = 1;
    result = supervise(build, NULL);
    if (result.reason != COMMAND || result.code) goto cleanup;
    if (!regular_output(olean, 1) ||
        !regular_output(server, 0) || !regular_output(priv, 0)) {
        note("sandbox: Lean did not leave a regular compiled module\n");
        result = (struct result){SETUP, 126};
        goto cleanup;
    }
    *phase = 2;
    *split = used;
    result = supervise(checker, NULL);
cleanup:
    fd = open(stage, O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd >= 0) {
        for (size_t i = 0; i < sizeof(stage_files) / sizeof(stage_files[0]); i++)
            (void)unlinkat(fd, stage_files[i], 0);
        close(fd);
    }
    (void)unlinkat(dir, strrchr(stage, '/') + 1, AT_REMOVEDIR);
done:
    close(dir);
fault:
    if (!*phase) note("sandbox: could not stage regular frozen source and statement\n");
    return result;
}

static int storage_full(int error) { return error == ENOSPC || error == EDQUOT; }

static int capture_command(const char *path, char *const argv[]) {
    struct capture capture = {.data = malloc(CAP_HEAD + CAP_TAIL)};
    if (!capture.data) return cap_fault(CAP_RUN_FRAME, "could not allocate output capture", ENOMEM);
    int artifact = -1, full = 0;
    if (*path) {
        artifact = cap_open(path, O_WRONLY | O_CREAT | O_EXCL, 0600);
        int error = artifact < 0 ? errno : 0;
        if (artifact >= 0 && fchmod(artifact, 0600) < 0) {
            error = errno;
            close(artifact);
            unlink(path);
            artifact = -1;
        }
        if (error) {
            if (storage_full(error)) full = error;
            else {
                free(capture.data);
                return cap_fault(CAP_RUN_FRAME, "could not create private output artifact; command not started", error);
            }
        }
    }

    struct result result = supervise(argv, &capture);
    struct cap_file file;
    file.fd = artifact;
    cap_index(&file, &capture);
    if (cancellation_requested()) result = (struct result){CANCELLED, 130};
    if (artifact >= 0) {
        int failed = 0;
        if (result.reason != CANCELLED &&
            (cap_save(&file) < 0 || fchmod(artifact, 0400) < 0 || fsync(artifact) < 0))
            failed = errno;
        if (close(artifact) < 0 && !failed) failed = errno;
        if (cancellation_requested()) result = (struct result){CANCELLED, 130};
        if (failed || result.reason == CANCELLED) {
            (void)unlink(path);
            artifact = -1;
            if (storage_full(failed)) full = failed;
            else if (failed && result.reason != CANCELLED) {
                free(capture.data);
                return cap_fault(CAP_RUN_FRAME, "could not finalize output artifact after execution; command exit is not available", failed);
            }
        }
    }
    struct cap_text preview;
    preview.used = 0;
    int error = cap_preview(&file, &preview, artifact >= 0) < 0 ? errno : 0;
    free(capture.data);
    if (cancellation_requested()) {
        result = (struct result){CANCELLED, 130};
        if (artifact >= 0) (void)unlink(path);
        artifact = -1;
    }
    const char *fault = "could not render command preview after execution; command exit is not available";
    if (error) {
        if (artifact >= 0) (void)unlink(path);
        return cap_fault(CAP_RUN_FRAME, fault, error);
    }

    if (full && cap_printf(&preview, "Raw output unavailable (%s): "
                          "original bytes [0,%" PRIu64 ") were not retained.\n",
                          strerror(full), file.disk.bytes) < 0)
        return cap_fault(CAP_RUN_FRAME, fault, errno);
    if (result.reason == SETUP && cap_printf(&preview, "sandbox: %s: %s\n",
        capture.supervisor_fault, strerror(capture.supervisor_errno)) < 0) {
        if (artifact >= 0) (void)unlink(path);
        return cap_fault(CAP_RUN_FRAME, fault, errno);
    }
    uint64_t retained = artifact < 0 ? 0 : file.disk.section[0].hi;
    if (artifact >= 0 && file.disk.sections == 2) retained += CAP_TAIL;
    uint64_t fields[] = {peak, file.disk.bytes, file.disk.lines, retained};
    unsigned char metadata[34] = {(unsigned char)result.reason, (unsigned char)result.code};
    for (size_t i = 0; i < sizeof(fields) / sizeof(fields[0]); i++)
        for (unsigned byte = 0; byte < 8; byte++)
            metadata[2 + 8 * i + byte] = (unsigned char)(fields[i] >> (56 - byte * 8));
    if (cap_reply(CAP_RUN_FRAME, 0, metadata, sizeof(metadata)) < 0 ||
        write_all(STDOUT_FILENO, preview.data, preview.used) < 0) {
        if (artifact >= 0) (void)unlink(path);
    }
    return 0;
}

static unsigned long number(const char *text, unsigned long lower, unsigned long upper) {
    char *end;
    errno = 0;
    unsigned long n = strtoul(text, &end, 10);
    if (errno || !*text || *end || n < lower || n > upper) exit(126);
    return n;
}

int main(int argc, char *argv[]) {
    if (argc == 8 && !strcmp(argv[1], "read-captured")) {
        uint64_t start = number(argv[3], 0, INT64_MAX - 200);
        uint64_t count = number(argv[4], 1, 200);
        int tail = (int)number(argv[5], 0, 1), raw = (int)number(argv[6], 0, 1);
        uint64_t offset = number(argv[7], 0, INT64_MAX);
        if ((!start) != tail || (raw && (tail || count != 1)) || (!raw && offset))
            return cap_fault(CAP_READ_FRAME, "invalid output page coordinates", 0);
        (void)signal(SIGPIPE, SIG_IGN);
        return cap_read_command(argv[2], start, count, tail, raw, offset);
    }
    if (argc < 7 || argv[1][0] != '/') return 126;
    deadline = now_ms() + (int64_t)number(argv[2], 1, 1800000);
    capacity = number(argv[3], 1, 1024 * 1024);
    address_limit = (rlim_t)number(argv[4], 128, 65536) * 1024 * 1024;
    if (prctl(PR_SET_CHILD_SUBREAPER, 1) < 0) return 126;
    struct sigaction action = {.sa_handler = on_signal};
    if (sigemptyset(&action.sa_mask) || sigaction(SIGTERM, &action, NULL) ||
        sigaction(SIGINT, &action, NULL) || sigaction(SIGHUP, &action, NULL)) return 126;
    (void)signal(SIGPIPE, SIG_IGN);
    if (argc >= 8 && !strcmp(argv[5], "run-captured")) {
        const char *path = argv[6];
        argv[6] = argv[1];
        return capture_command(path, argv + 6);
    }
    output = malloc(capacity);
    if (!output) return 126;
    unsigned phase = 0;
    size_t split = 0;
    struct result result;
    if (!strcmp(argv[5], "run")) {
        argv[5] = argv[1];
        result = supervise(argv + 5, NULL);
    } else if (!strcmp(argv[5], "verify") && argc >= 13) {
        unsigned long length = number(argv[9], 1, (unsigned long)argc - 12);
        /* A separator slot is needed for each child's argv[0] even though
         * the launcher path occurs only once in the Port argument list. */
        char **build = argv + 9, **checker = argv + 10 + length;
        if (strcmp(checker[0], "--checker")) return 126;
        char **build_argv = calloc(length + 2, sizeof(*build_argv));
        if (!build_argv) return 126;
        build_argv[0] = checker[0] = argv[1];
        memcpy(build_argv + 1, build + 1, length * sizeof(*build_argv));
        result = verify(argv[6], argv[7], argv[8], build_argv, checker, &phase, &split);
        free(build_argv);
    } else return 126;

    /* Separate driver metadata from untrusted command output. */
    unsigned char header[15] = {(unsigned char)result.reason, (unsigned char)result.code, (unsigned char)phase};
    for (unsigned i = 0; i < 8; i++) header[3 + i] = (unsigned char)(peak >> (56 - i * 8));
    for (unsigned i = 0; i < 4; i++) header[11 + i] = (unsigned char)(split >> (24 - i * 8));
    if (write_all(STDOUT_FILENO, header, sizeof(header)) == 0) (void)write_all(STDOUT_FILENO, output, used);
    free(output);
    return 0;
}
