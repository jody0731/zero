/* Small installed reader. The shell dispatcher handles every fallback. */
#define _GNU_SOURCE
#include <limits.h>
#include "../posix_status.h"

int main(int argc, char **argv) {
    char engine[PATH_MAX];
    if ((argc != 3 && !(argc == 4 && !strcmp(argv[3], "--json")))
            || strcmp(argv[2], "status") || !realpath(argv[1], engine))
        return 1;
    return active_status(engine, argc == 4) ? 0 : 1;
}
