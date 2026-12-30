/* Single-use local sender. The Bot and this program independently verify the
 * peer. Only the Bot interprets the declarative packet. No network endpoint,
 * config files, dynamic commands or alternate destinations. */
#define _GNU_SOURCE
#include <openssl/sha.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <zlib.h>

enum { IMAGE = 40, MAX_PACKED = 4128, MAX_FRAME = 4096, MAX_REPLY = 256 };

static int digit(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}

static int decode(const char *hex, unsigned char *out, size_t n) {
    if (strlen(hex) != n * 2) return 0;
    for (size_t i = 0; i < n; ++i) {
        int hi = digit(hex[2*i]), lo = digit(hex[2*i + 1]);
        if (hi < 0 || lo < 0) return 0;
        out[i] = (unsigned char)(16 * hi + lo);
    }
    return 1;
}

/* The signed-off planner hashes image + NUL + compressed packet. This
 * protects transport integrity. It does not grant release authority. */
static size_t frame(char **args, unsigned char *out) {
    const char *image = getenv("APP_COMMIT"), *enabled = getenv("RESIDENT_SEARCH");
    if (!enabled || strcmp(enabled, "1") || !image || strlen(image) != IMAGE ||
        strcmp(image, args[1]) || strspn(image, "0123456789abcdef") != IMAGE) return 0;

    unsigned char input[IMAGE + 1 + MAX_PACKED], expected[SHA256_DIGEST_LENGTH];
    unsigned char actual[SHA256_DIGEST_LENGTH];
    unsigned char *compressed = input + IMAGE + 1;
    size_t n = strlen(args[2]) / 2;
    if (!n || n > MAX_PACKED || !decode(args[2], compressed, n) ||
        !decode(args[3], expected, sizeof expected)) return 0;
    memcpy(input, image, IMAGE + 1);
    if (!SHA256(input, IMAGE + 1 + n, actual) ||
        memcmp(actual, expected, sizeof actual)) return 0;

    uLong used = n;
    uLongf size = MAX_FRAME;
    if (uncompress2(out, &size, compressed, &used) != Z_OK || used != n ||
        !size || memchr(out, '\n', size) || memchr(out, 0, size)) return 0;
    out[size] = '\n';
    return size + 1;
}

static int exchange(int fd, const unsigned char *data, size_t length) {
    static const char name[] = "\0con9sole-resident-search-v1";
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    _Static_assert(sizeof name - 1 <= sizeof addr.sun_path, "invalid endpoint");
    memcpy(addr.sun_path, name, sizeof name - 1);
    if (connect(fd, (struct sockaddr *)&addr,
                offsetof(struct sockaddr_un, sun_path) + sizeof name - 1)) return 0;
    struct ucred owner = {0};
    socklen_t len = sizeof owner;
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &owner, &len) ||
        len != sizeof owner || owner.uid != 10001) return 0;

    while (length) {
        ssize_t sent = send(fd, data, length, MSG_NOSIGNAL);
        if (sent <= 0) return 0;
        data += sent;
        length -= (size_t)sent;
    }
    if (shutdown(fd, SHUT_WR)) return 0;
    unsigned char reply[MAX_REPLY];
    size_t total = 0;
    while (total < sizeof reply) {
        ssize_t got = read(fd, reply + total, sizeof reply - total);
        if (got < 0) return 0;
        if (!got) {
            if (!total || memchr(reply, '\n', total) != reply + total - 1) return 0;
            return write(STDOUT_FILENO, reply, total) == (ssize_t)total;
        }
        total += (size_t)got;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 4) return 1;
    alarm(4);
    unsigned char data[MAX_FRAME + 1];
    size_t n = frame(argv, data);
    if (!n) return 1;
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return 1;
    int ok = exchange(fd, data, n);
    return close(fd) == 0 && ok ? 0 : 1;
}
