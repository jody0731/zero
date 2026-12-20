/* Passive read of server/status from a native command. The server owns
   admission and the user-facing table. A missing or different generation,
   a changed wire shape or a large reply takes the full Python launcher. */
#include <stdio.h>
#include <string.h>

static int status_text(char *reply, int length) {
    const char prefix[] = "{\"ok\": true, \"terminal\": \"";
    if (length < (int)sizeof(prefix) + 2 || strncmp(reply, prefix, sizeof(prefix) - 1)
            || strcmp(reply + length - 3, "\"}\n")) return 0;

    /* Only the escapes emitted for printable text and line breaks. */
    char *out = reply;
    const char *end = reply + length - 3;
    for (const char *s = reply + sizeof(prefix) - 1; s < end; ++s) {
        if ((unsigned char)*s < 32 || *s == '"') return 0;
        if (*s != '\\') *out++ = *s;
        else if (++s == end) return 0;
        else if (*s == 'n') *out++ = '\n';
        else if (*s == '\\' || *s == '"') *out++ = *s;
        else return 0;
    }
    return (int)(out - reply);
}

/* Accept only the ordered wire projection emitted by server.status.View.
   Richer replies and unfamiliar escaping go through the Python decoder. */
static int status_take(const char **cursor, const char *literal) {
    size_t size = strlen(literal);
    if (strncmp(*cursor, literal, size)) return 0;
    *cursor += size;
    return 1;
}

static int status_string(const char **cursor, int empty) {
    const unsigned char *p = (const unsigned char *)*cursor;
    if (*p++ != '"' || (!empty && *p == '"')) return 0;
    while (*p != '"') {
        if (*p < 32) return 0;
        if (*p == '\\') {
            ++p;
            if (*p != '\\' && *p != '"') return 0;
        }
        ++p;
    }
    *cursor = (const char *)(p + 1);
    return 1;
}

static int status_rows(const char **cursor, int core) {
    static const char *const required[] = {
        "\"search\"", "\"stt\"", "\"tts\"", "\"image\"", "\"video\"", "\"browser\"", "\"desktop\""
    };
    const char *extra[512];
    int rows = 0;
    const int count = (int)(sizeof(required) / sizeof(*required));
    do {
        if (!status_take(cursor, "{\"id\": ")) return 0;
        if (core) {
            if (!status_take(cursor, rows ? "\"shell\"" : "\"reasoning\"")) return 0;
        } else if (rows < count) {
            if (!status_take(cursor, required[rows])) return 0;
        } else {
            const char *key = *cursor;
            int index = rows - count;
            if (index >= (int)(sizeof(extra) / sizeof(*extra)) ||
                    (strncmp(key, "\"mcp-", 5) && strncmp(key, "\"pair-", 6)
                     && strncmp(key, "\"caller-", 8)) || !status_string(cursor, 0)) return 0;
            for (int i = 0; i < index; ++i)
                if (!strncmp(key, extra[i], (size_t)(*cursor - key))) return 0;
            extra[index] = key;
        }
        if (!status_take(cursor, ", \"name\": ") || !status_string(cursor, 0)
                || !status_take(cursor, ", \"detail\": ") || !status_string(cursor, 0)
                || !status_take(cursor, ", \"state\": ")
                || !(status_take(cursor, "\"live\"") || status_take(cursor, "\"off\"")
                     || status_take(cursor, "\"fault\""))
                || !status_take(cursor, ", \"page\": ")
                || !(status_take(cursor, "\"general\"") || status_take(cursor, "\"advanced\"")
                     || status_take(cursor, "\"health\"") || status_take(cursor, "\"mcp\"")
                     || status_take(cursor, "\"pairing\""))
                || !status_take(cursor, ", \"target\": ") || !status_string(cursor, 1)
                || !status_take(cursor, "}")) return 0;
        ++rows;
    } while (status_take(cursor, ", "));
    return core ? rows == 2 : rows >= count;
}

static int status_json(const char *cursor) {
    return status_take(&cursor, "{\"ok\": true, \"core\": [") && status_rows(&cursor, 1)
        && status_take(&cursor, "], \"extensions\": [") && status_rows(&cursor, 0)
        && !strcmp(cursor, "], \"verified\": false}\n");
}

static int active_status(const char *engine, int as_json) {
    static char request[262144], reply[1048576];
    int n = snprintf(request, sizeof(request),
        "{\"protocol\":%d,\"message\":\"server/status\",\"source\":\"cli\","
        "\"terminal\":%s,\"engine\":\"", ZERO_PROTOCOL, as_json ? "false" : "true");
    if (n < 0) return 0;
    for (const char *p = engine; *p; ++p) {
        if ((unsigned char)*p < 32 || n > (int)sizeof(request) - 6) return 0;
        if (*p == '\\' || *p == '"') request[n++] = '\\';
        request[n++] = *p;
    }
    memcpy(request + n, "\"}\n", 3);
    int length = status_exchange(request, n + 3, reply, (int)sizeof(reply) - 1);
    if (length <= 0 || memchr(reply, '\0', length) || memchr(reply, '\n', length) != reply + length - 1)
        return 0;
    reply[length] = '\0';
    if (as_json) {
        if (!status_json(reply)) return 0;
    } else {
        length = status_text(reply, length);
        if (!length) return 0;
    }
    status_print(reply, length);
    return 1;
}
