/* Use the same UID-checked process socket as the regular client. */
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

static int status_exchange(const char *request, int count, char *reply, int limit) {
    const char *home = getenv("ZERO_HOME");
    const char *suffix = "";
    if (!home || !*home) {
        home = getenv("HOME");
        suffix = "/.zero";
    }
    if (!home || *home != '/') return 0;
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    int n = snprintf(address.sun_path, sizeof(address.sun_path), "%s%s/run/zero.sock", home, suffix);
    /* Unusual and long home paths use the regular endpoint resolver. */
    if (n <= 0 || (size_t)n >= sizeof(address.sun_path)) return 0;
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return 0;
    int length = 0, flags = 0;
    struct timeval timeout = {1, 0};
    if (setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout))
            || setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout))
            || connect(fd, (struct sockaddr *)&address, sizeof(address))) goto done;
#ifdef __APPLE__
    uid_t uid;
    gid_t gid;
    int suppress = 1;
    if (getpeereid(fd, &uid, &gid) || uid != getuid()
            || setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &suppress, sizeof(suppress))) goto done;
#else
    struct ucred peer;
    socklen_t size = sizeof(peer);
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &size) || peer.uid != getuid()) goto done;
    flags = MSG_NOSIGNAL;
#endif
    if (send(fd, request, count, flags) != count) goto done;
    while (length < limit) {
        ssize_t received = recv(fd, reply + length, limit - length, 0);
        if (received <= 0) break;
        length += (int)received;
        if (reply[length - 1] == '\n') break;
    }
done:
    close(fd);
    return length;
}

static void status_print(const char *reply, int length) {
    if (fwrite(reply, 1, length, stdout) != (size_t)length || fflush(stdout)) exit(2);
}

#include "status.h"
