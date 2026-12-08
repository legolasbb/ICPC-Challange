FROM gcc:13.3.0-bookworm

RUN /usr/local/bin/g++ --version && /usr/bin/timeout --version

RUN cat <<'EOF' > /tmp/run_payload.c \
    && gcc -O2 -Wall -Wextra /tmp/run_payload.c -o /usr/local/bin/run-cpp-payload \
    && chmod 0555 /usr/local/bin/run-cpp-payload \
    && rm -f /tmp/run_payload.c
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

static int read_exact(int fd, uint8_t *buf, size_t n) {
    size_t done = 0;
    while (done < n) {
        ssize_t r = read(fd, buf + done, n - done);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) return -1;
        done += (size_t)r;
    }
    return 0;
}

static int write_exact(int fd, const uint8_t *buf, size_t n) {
    size_t done = 0;
    while (done < n) {
        ssize_t w = write(fd, buf + done, n - done);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        done += (size_t)w;
    }
    return 0;
}

int main(void) {
    uint8_t hdr[4];
    if (read_exact(0, hdr, 4) != 0) return 111;
    uint32_t len = ((uint32_t)hdr[0] << 24) | ((uint32_t)hdr[1] << 16) |
                   ((uint32_t)hdr[2] << 8) | (uint32_t)hdr[3];
    if (len == 0 || len > 16u * 1024u * 1024u) return 112;
    uint8_t *buf = (uint8_t *)malloc(len);
    if (!buf) return 113;
    if (read_exact(0, buf, len) != 0) return 114;
    int out = open("/tmp/sol", O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0700);
    if (out < 0) return 115;
    if (write_exact(out, buf, len) != 0) return 116;
    close(out);
    free(buf);
    char *argv[] = {"/tmp/sol", NULL};
    execv("/tmp/sol", argv);
    return 117;
}
EOF

WORKDIR /tmp
