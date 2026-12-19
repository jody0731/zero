/* Keep the code running the server and desktop in the same signed process across updates. */
#include <Python.h>
#include <mach-o/dyld.h>
#include <limits.h>
#include <stdlib.h>
#include <string.h>

#ifdef ZERO_DISTRIBUTION
#include <dlfcn.h>
#include <stdio.h>
#include "../posix_status.h"

static char PYTHON[PATH_MAX], ENTRY[PATH_MAX], SERVER[PATH_MAX], KEYRING[PATH_MAX];
static void *runtime;

static void *symbol(const char *name) {
    void *function = dlsym(runtime, name);
    if (!function) {
        fprintf(stderr, "Missing runtime symbol %s.\n", name);
        exit(1);
    }
    return function;
}

#define LOAD(name) ((__typeof__(&name))symbol(#name))
#define PyStatus_Exception LOAD(PyStatus_Exception)
#define Py_ExitStatusException LOAD(Py_ExitStatusException)
#define PyPreConfig_InitIsolatedConfig LOAD(PyPreConfig_InitIsolatedConfig)
#define Py_PreInitialize LOAD(Py_PreInitialize)
#define PyConfig_InitIsolatedConfig LOAD(PyConfig_InitIsolatedConfig)
#define PyConfig_SetBytesString LOAD(PyConfig_SetBytesString)
#define PyConfig_SetBytesArgv LOAD(PyConfig_SetBytesArgv)
#define Py_InitializeFromConfig LOAD(Py_InitializeFromConfig)
#define PyConfig_Clear LOAD(PyConfig_Clear)
#define PyUnicode_DecodeFSDefault LOAD(PyUnicode_DecodeFSDefault)
#define PySys_SetObject LOAD(PySys_SetObject)
#define Py_RunMain LOAD(Py_RunMain)

static int join(char *out, const char *root, const char *suffix) {
    int length = snprintf(out, PATH_MAX, "%s/%s", root, suffix);
    return length > 0 && length < PATH_MAX;
}

static int locate(const char *launcher, const char *server, int query, int as_json) {
    char dir[PATH_MAX], file[PATH_MAX], base[PATH_MAX], root[PATH_MAX], buf[512];
    strlcpy(dir, launcher, sizeof(dir));
    *strrchr(dir, '/') = 0;
    if (!join(file, dir, "zero.store")) return 0;
    FILE *link = fopen(file, "r");
    if (link) {
        int ok = fgets(base, sizeof(base), link) != NULL;
        fclose(link);
        if (!ok || !strchr(base, '\n')) return 0;
        base[strcspn(base, "\r\n")] = 0;
        if (*base == '/') strlcpy(file, base, sizeof(file));
        else if (!join(file, dir, base)) return 0;
        if (!realpath(file, base) || !join(file, base, "current.json")) return 0;
        FILE *json = fopen(file, "r");
        if (!json) return 0;
        ok = fgets(buf, sizeof(buf), json) != NULL;
        fclose(json);
        const char head[] = "{\"current\":\"versions/";
        if (!ok || strncmp(buf, head, sizeof(head) - 1)) return 0;
        char *value = buf + sizeof(head) - 1;
        size_t n = strspn(value, "0123456789.");
        if (!n || n > 40 || value[n] != '"' || *value == '.') return 0;
        value[n] = 0;
        if (strstr(value, "..") || !join(file, base, "versions")) return 0;
        /* START admission can select an older installed engine for this home. */
        if (server) {
            size_t prefix = strlen(file);
            if (strncmp(server, file, prefix) || server[prefix] != '/') return 0;
            const char *generation = server + prefix + 1;
            n = strspn(generation, "0123456789.");
            if (!n || n > 40 || *generation == '.' || strstr(generation, "..")
                || strcmp(generation + n, "/zero/server/main.py")) return 0;
            memcpy(value, generation, n);
            value[n] = 0;
        }
        if (!join(root, file, value)) return 0;
    } else {
        *strrchr(dir, '/') = 0;
        strlcpy(root, dir, sizeof(root));
    }
    if (query && join(file, root, "zero") && active_status(file, as_json)) exit(0);
    if (!join(file, root, "python/lib/libpython3.14t.dylib")) return 0;
    runtime = dlopen(file, RTLD_NOW | RTLD_GLOBAL);
    return runtime && join(PYTHON, root, "python/bin/python3")
        && join(ENTRY, root, "zero/apps/cli/main.py")
        && join(SERVER, root, "zero/server/main.py")
        && join(KEYRING, root, "zero/operating_system/keyring.py");
}
#else
#include "installation.h"
#endif

static void check(PyStatus status) {
    if (PyStatus_Exception(status))
        Py_ExitStatusException(status);
}

int main(int argc, char **argv) {
    char raw[PATH_MAX], launcher[PATH_MAX];
    uint32_t length = sizeof(raw);
    if (_NSGetExecutablePath(raw, &length) || !realpath(raw, launcher))
        return 1;
    setenv("ZERO_LAUNCHER", launcher, 1);

#ifdef ZERO_DISTRIBUTION
    int query = (argc == 2 || (argc == 3 && !strcmp(argv[2], "--json"))) && !strcmp(argv[1], "status");
    const char *server = argc > 2 && !strcmp(argv[1], "--server-entry") ? argv[2] : NULL;
    if (!locate(launcher, server, query, argc == 3)) {
        fprintf(stderr, "Cannot resolve ZERO's engine from its installation.\n");
        return 1;
    }
#endif
    PyPreConfig pre;
    PyPreConfig_InitIsolatedConfig(&pre);
    pre.utf8_mode = 1;
    check(Py_PreInitialize(&pre));
    PyConfig config;
    PyConfig_InitIsolatedConfig(&config);
    /* Restore CPython's normal broken-pipe handling for disconnecting clients.
       The isolated embedding default would let SIGPIPE kill the whole server. */
    config.install_signal_handlers = 1;
    config.parse_argv = 0;
    config.write_bytecode = 0;
    check(PyConfig_SetBytesString(&config, &config.program_name, PYTHON));
    check(PyConfig_SetBytesString(&config, &config.executable, PYTHON));
    if (argc > 2 && !strcmp(argv[1], "--server-entry")) {
        argv += 2;
        argc -= 2;
        argv[0] = SERVER;
    } else if (argc == 5 && !strcmp(argv[1], "--keyring-entry")) {
        argv++;
        argc--;
        argv[0] = KEYRING;
    } else {
        argv[0] = ENTRY;
    }
    check(PyConfig_SetBytesString(&config, &config.run_filename, argv[0]));
    check(PyConfig_SetBytesArgv(&config, argc, argv));
    check(Py_InitializeFromConfig(&config));
    PyConfig_Clear(&config);
    PyObject *path = PyUnicode_DecodeFSDefault(launcher);
    if (!path || PySys_SetObject("_zero_launcher", path))
        return 1;
#ifdef ZERO_DISTRIBUTION
    LOAD(Py_DecRef)(path);
#else
    Py_DECREF(path);
#endif
    return Py_RunMain();
}
