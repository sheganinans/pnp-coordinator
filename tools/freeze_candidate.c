#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

/* stdout is only candidate bytes. Keep these statuses in sync with proof_os_ffi. */
enum {
    INVALID_ARGUMENT = 2,
    SCRATCH_UNAVAILABLE = 3,
    CANDIDATE_NOT_REGULAR = 4,
    CANDIDATE_TOO_LARGE = 5,
    CANDIDATE_READ_FAILED = 6,
    OUTPUT_FAILED = 7,
    MAX_BYTES = 512 * 1024,
};

static int write_all(const char *bytes, size_t count)
{
    while (count > 0) {
        ssize_t written = write(STDOUT_FILENO, bytes, count);
        if (written < 0 && errno == EINTR)
            continue;
        if (written <= 0)
            return OUTPUT_FAILED;
        bytes += written;
        count -= (size_t)written;
    }
    return 0;
}

int main(int argc, char *argv[])
{
    if (argc != 3 || argv[1][0] != '/' || argv[2][0] == '\0' ||
        strchr(argv[2], '/') != NULL || strcmp(argv[2], ".") == 0 ||
        strcmp(argv[2], "..") == 0)
        return INVALID_ARGUMENT;

    int scratch = open(argv[1], O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (scratch < 0)
        return SCRATCH_UNAVAILABLE;

    /* Inspect an O_PATH handle before opening it for I/O. It neither follows a
       final symlink nor opens a raced FIFO or device for I/O. Reopen only the
       verified inode through procfs, not its mutable name in scratch. */
    int candidate = openat(scratch, argv[2], O_PATH | O_NOFOLLOW | O_CLOEXEC);
    close(scratch);
    struct stat info;
    if (candidate < 0 || fstat(candidate, &info) < 0 || !S_ISREG(info.st_mode))
        return CANDIDATE_NOT_REGULAR;
    if (info.st_size < 0 || info.st_size > MAX_BYTES)
        return CANDIDATE_TOO_LARGE;

    char fd_path[64];
    int length = snprintf(fd_path, sizeof(fd_path), "/proc/self/fd/%d", candidate);
    if (length < 0 || (size_t)length >= sizeof(fd_path))
        return CANDIDATE_READ_FAILED;
    int input = open(fd_path, O_RDONLY | O_CLOEXEC);
    close(candidate);
    if (input < 0)
        return CANDIDATE_READ_FAILED;

    size_t total = 0;
    char buffer[32 * 1024];
    for (;;) {
        size_t left = MAX_BYTES - total;
        size_t wanted = left >= sizeof(buffer) ? sizeof(buffer) : left + 1;
        ssize_t count = read(input, buffer, wanted);
        if (count < 0 && errno == EINTR)
            continue;
        if (count < 0)
            return CANDIDATE_READ_FAILED;
        if (count == 0)
            return 0;
        if ((size_t)count > left)
            return CANDIDATE_TOO_LARGE;
        int result = write_all(buffer, (size_t)count);
        if (result != 0)
            return result;
        total += (size_t)count;
    }
}
