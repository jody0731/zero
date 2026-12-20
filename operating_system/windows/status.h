/* Same local pipe and process-owner check as door.connect. The server
   identifies this PID and checks job membership before sharing the stream. */
#include <winsock2.h>
#include <bcrypt.h>
#include <stdlib.h>
#pragma comment(lib, "ws2_32.lib")
#pragma comment(lib, "advapi32.lib")
#pragma comment(lib, "bcrypt.lib")

static int status_pipe_name(wchar_t name[64]) {
    const wchar_t *home = _wgetenv(L"ZERO_HOME");
    const wchar_t *leaf = L"run\\zero.sock";
    if (!home || !*home) {
        /* Match the Windows client's expansion of ~/.zero. */
        home = _wgetenv(L"USERPROFILE");
        leaf = L".zero\\run\\zero.sock";
    }
    /* Let the full endpoint resolver handle redirects and unusual paths. */
    static wchar_t path[32768], lower[32768];
    if (!home || !*home || home[1] != L':' || (home[2] != L'\\' && home[2] != L'/')
            || !joined(path, home, leaf)) return 0;
    for (wchar_t *p = path; *p; ++p) if (*p == L'/') *p = L'\\';
    if (!LCMapStringEx(LOCALE_NAME_INVARIANT, LCMAP_LOWERCASE, path, -1, lower, 32768, NULL, NULL, 0))
        return 0;
    static char bytes[131072];
    unsigned char digest[32];
    int count = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, lower, -1, bytes, sizeof(bytes), NULL, NULL);
    if (!count || BCryptHash(BCRYPT_SHA256_ALG_HANDLE, NULL, 0,
                             (PUCHAR)bytes, count - 1, digest, sizeof(digest)) != 0) return 0;
    int offset = swprintf_s(name, 64, L"\\\\.\\pipe\\zero-");
    if (offset < 0) return 0;
    for (int i = 0; i < 16; ++i)
        if (swprintf_s(name + offset + 2*i, 3, L"%02x", digest[i]) != 2) return 0;
    return 1;
}

static int status_owner(HANDLE pipe) {
    ULONG pid;
    if (!GetNamedPipeServerProcessId(pipe, &pid)) return 0;
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, pid);
    if (!process) return 0;
    HANDLE server = NULL, client = NULL;
    union { TOKEN_USER user; BYTE bytes[sizeof(TOKEN_USER) + SECURITY_MAX_SID_SIZE]; } a, b;
    DWORD n;
    int valid = OpenProcessToken(process, TOKEN_QUERY, &server)
        && OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &client)
        && GetTokenInformation(server, TokenUser, &a, sizeof(a), &n)
        && GetTokenInformation(client, TokenUser, &b, sizeof(b), &n)
        && EqualSid(a.user.User.Sid, b.user.User.Sid)
        && WaitForSingleObject(process, 0) == WAIT_TIMEOUT;
    if (server) CloseHandle(server);
    if (client) CloseHandle(client);
    CloseHandle(process);
    return valid;
}

static int status_transfer(HANDLE pipe, void *bytes, DWORD length, int sending) {
    OVERLAPPED operation = {0};
    DWORD n = 0;
    BOOL done = sending ? WriteFile(pipe, bytes, length, &n, &operation)
                        : ReadFile(pipe, bytes, length, &n, &operation);
    if (!done && GetLastError() == ERROR_IO_PENDING) {
        done = GetOverlappedResultEx(pipe, &operation, &n, 1000, FALSE);
        if (!done) {
            CancelIoEx(pipe, &operation);
            GetOverlappedResult(pipe, &operation, &n, TRUE);
        }
    }
    return done && n == length;
}

static SOCKET status_stream(void) {
    wchar_t name[64];
    if (!status_pipe_name(name)) return INVALID_SOCKET;
    HANDLE pipe = CreateFileW(name, GENERIC_READ | GENERIC_WRITE, 0, NULL, OPEN_EXISTING,
                              FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, NULL);
    if (pipe == INVALID_HANDLE_VALUE) return INVALID_SOCKET;
    SOCKET connection = INVALID_SOCKET;
    DWORD length;
    WSAPROTOCOL_INFOW share;
    char ack = '1';
    if (status_owner(pipe) && status_transfer(pipe, &length, sizeof(length), 0)
            && length == sizeof(share) && status_transfer(pipe, &share, length, 0)) {
        connection = WSASocketW(FROM_PROTOCOL_INFO, FROM_PROTOCOL_INFO, FROM_PROTOCOL_INFO,
                                &share, 0, WSA_FLAG_OVERLAPPED | WSA_FLAG_NO_HANDLE_INHERIT);
        if (connection != INVALID_SOCKET && !status_transfer(pipe, &ack, 1, 1)) {
            closesocket(connection);
            connection = INVALID_SOCKET;
        }
    }
    CloseHandle(pipe);
    return connection;
}

static int status_exchange(const char *request, int count, char *reply, int limit) {
    WSADATA data;
    if (WSAStartup(MAKEWORD(2, 2), &data)) return 0;
    SOCKET channel = status_stream();
    int length = 0;
    if (channel != INVALID_SOCKET) {
        const DWORD timeout = 1000;
        if (!setsockopt(channel, SOL_SOCKET, SO_RCVTIMEO, (const char *)&timeout, sizeof(timeout))
                && !setsockopt(channel, SOL_SOCKET, SO_SNDTIMEO, (const char *)&timeout, sizeof(timeout))
                && send(channel, request, count, 0) == count) {
            while (length < limit) {
                int received = recv(channel, reply + length, limit - length, 0);
                if (received <= 0) break;
                length += received;
                if (reply[length - 1] == '\n') break;
            }
        }
        closesocket(channel);
    }
    WSACleanup();
    return length;
}

static void status_print(const char *reply, int length) {
    HANDLE output = GetStdHandle(STD_OUTPUT_HANDLE);
    DWORD mode, n;
    if (GetConsoleMode(output, &mode)) {
        wchar_t *wide = malloc(sizeof(wchar_t) * length);
        int chars = wide ? MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, reply, length, wide, length) : 0;
        if (!chars) exit(1);
        for (int offset = 0; offset < chars; offset += n) {
            DWORD chunk = (DWORD)(chars - offset);
            if (chunk > 4096) {
                chunk = 4096;
                if (IS_HIGH_SURROGATE(wide[offset + chunk - 1])) --chunk;
            }
            if (!WriteConsoleW(output, wide + offset, chunk, &n, NULL) || !n) exit(1);
        }
        free(wide);
    } else {
        for (int offset = 0; offset < length; offset += n)
            if (!WriteFile(output, reply + offset, length - offset, &n, NULL) || !n) exit(1);
    }
}

#include "../status.h"

static int status_query(const wchar_t *root, int as_json) {
    static wchar_t engine[32768];
    static char path[131072];
    return joined(engine, root, L"zero")
        && WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, engine, -1, path, sizeof(path), NULL, NULL)
        && active_status(path, as_json);
}
