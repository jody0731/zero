/* A console PE for the installed command and its active status query. */
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0A00
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <wchar.h>

#ifdef ZERO_DISTRIBUTION
#include <pathcch.h>
#pragma comment(lib, "pathcch.lib")

static wchar_t PYTHON[32768], ENTRY[32768];

static int joined(wchar_t *out, const wchar_t *dir, const wchar_t *relative) {
    return SUCCEEDED(PathCchCombineEx(out, 32768, dir, relative, PATHCCH_ALLOW_LONG_PATHS));
}

#include "status.h"

static int locate(wchar_t *path) {
    static wchar_t file[32768], root[32768], relative[32768];
    static char buffer[131072];
    if (FAILED(PathCchRemoveFileSpec(path, 32768)) || !joined(file, path, L"zero.store"))
        return 0;
    FILE *link = _wfopen(file, L"rb");
    if (link) {
        int ok = fgets(buffer, sizeof(buffer), link) != NULL;
        fclose(link);
        if (!ok || !strchr(buffer, '\n')) return 0;
        buffer[strcspn(buffer, "\r\n")] = 0;
        if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, buffer, -1, relative, 32768)
                || !joined(root, path, relative) || !joined(file, root, L"current.json"))
            return 0;
        FILE *json = _wfopen(file, L"rb");
        if (!json) return 0;
        ok = fgets(buffer, sizeof(buffer), json) != NULL;
        fclose(json);
        const char head[] = "{\"current\":\"versions/";
        if (!ok || strncmp(buffer, head, sizeof(head) - 1)) return 0;
        char *value = buffer + sizeof(head) - 1;
        size_t n = strspn(value, "0123456789.");
        if (!n || n > 40 || value[n] != '"' || *value == '.') return 0;
        value[n] = 0;
        if (strstr(value, "..")) return 0;
        if (swprintf_s(relative, 32768, L"versions\\%hs", value) < 0
                || !joined(path, root, relative)) return 0;
    } else if (FAILED(PathCchRemoveFileSpec(path, 32768))) return 0;
    return joined(PYTHON, path, L"python\\python.exe") && joined(ENTRY, path, L"zero\\apps\\cli\\main.py");
}
#else
#include "installation.h"
#endif

int wmain(int argc, wchar_t **argv) {
    wchar_t path[32768];
    DWORD length = GetModuleFileNameW(NULL, path, 32768);
    if (!length || length == 32768 || !SetEnvironmentVariableW(L"ZERO_LAUNCHER", path))
        return 1;

#ifdef ZERO_DISTRIBUTION
    if (!locate(path)) {
        fwprintf(stderr, L"Invalid ZERO installation. Run the installer again.\n");
        return 1;
    }
    if ((argc == 2 || (argc == 3 && !wcscmp(argv[2], L"--json"))) && !wcscmp(argv[1], L"status")
            && status_query(path, argc == 3)) return 0;
#endif
    /* Skip just the program name. CRT arguments after it remain byte for byte intact. */
    const wchar_t *tail = GetCommandLineW();
    int quoted = 0;
    while (*tail && (quoted || (*tail != L' ' && *tail != L'\t'))) {
        if (*tail == L'"')
            quoted = !quoted;
        ++tail;
    }
    wchar_t command[32768];
    if (swprintf_s(command, 32768, L"\"%ls\" -I -B -X utf8 \"%ls\"%ls", PYTHON, ENTRY, tail) < 0)
        return 1;
    STARTUPINFOW startup = {sizeof(startup)};
    PROCESS_INFORMATION child = {0};
    if (!CreateProcessW(PYTHON, command, NULL, NULL, TRUE, 0, NULL, NULL, &startup, &child)) {
        fwprintf(stderr, L"Cannot launch ZERO (Windows error %lu).\n", GetLastError());
        return 1;
    }
    CloseHandle(child.hThread);
    DWORD code = 1;
    if (WaitForSingleObject(child.hProcess, INFINITE) == WAIT_OBJECT_0)
        GetExitCodeProcess(child.hProcess, &code);
    CloseHandle(child.hProcess);
    return (int)code;
}
