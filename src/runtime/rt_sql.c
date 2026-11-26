#ifndef _WIN32
#define _DARWIN_C_SOURCE
#define _DEFAULT_SOURCE
#define _XOPEN_SOURCE 700
#define _POSIX_C_SOURCE 200809L
#define _FILE_OFFSET_BITS 64
#endif

#include "keel/runtime/rt_sql.h"

#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <fcntl.h>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <io.h>
typedef SRWLOCK SqlMutex;
typedef CONDITION_VARIABLE SqlCond;
#define SQL_MUTEX_INITIALIZER SRWLOCK_INIT
#ifdef _MSC_VER
#define SQL_THREAD_LOCAL __declspec(thread)
#else
#define SQL_THREAD_LOCAL _Thread_local
#endif

static bool sync_init(SqlMutex* mutex, SqlCond* cond) {
    InitializeSRWLock(mutex);
    InitializeConditionVariable(cond);
    return true;
}

static void sync_destroy(SqlMutex* mutex, SqlCond* cond) {
    (void)mutex;
    (void)cond;
}

static void mutex_lock(SqlMutex* mutex) { AcquireSRWLockExclusive(mutex); }
static void mutex_unlock(SqlMutex* mutex) { ReleaseSRWLockExclusive(mutex); }
static void cond_wait(SqlCond* cond, SqlMutex* mutex) {
    SleepConditionVariableSRW(cond, mutex, INFINITE, 0);
}
static void cond_wake_all(SqlCond* cond) { WakeAllConditionVariable(cond); }
#else
#include <pthread.h>
#include <sys/file.h>
#include <unistd.h>
typedef pthread_mutex_t SqlMutex;
typedef pthread_cond_t SqlCond;
#define SQL_MUTEX_INITIALIZER PTHREAD_MUTEX_INITIALIZER
#define SQL_THREAD_LOCAL _Thread_local

static bool sync_init(SqlMutex* mutex, SqlCond* cond) {
    if (pthread_mutex_init(mutex, NULL) != 0) return false;
    if (pthread_cond_init(cond, NULL) == 0) return true;
    pthread_mutex_destroy(mutex);
    return false;
}

static void sync_destroy(SqlMutex* mutex, SqlCond* cond) {
    pthread_cond_destroy(cond);
    pthread_mutex_destroy(mutex);
}

static void mutex_lock(SqlMutex* mutex) { pthread_mutex_lock(mutex); }
static void mutex_unlock(SqlMutex* mutex) { pthread_mutex_unlock(mutex); }
static void cond_wait(SqlCond* cond, SqlMutex* mutex) { pthread_cond_wait(cond, mutex); }
static void cond_wake_all(SqlCond* cond) { pthread_cond_broadcast(cond); }
#endif

static SQL_THREAD_LOCAL const char* last_error;
static SQL_THREAD_LOCAL uint64_t thread_token;

static int64_t fail(const char* message) {
    last_error = message;
    return -1;
}

static const char out_of_memory[] = "out of memory";

static void* reserve_array(void* array, size_t* capacity, size_t needed, size_t item_size) {
    if (needed <= *capacity) return array;
    size_t max = SIZE_MAX / item_size;
    if (needed > max) return NULL;
    size_t grown = *capacity <= max / 2 ? *capacity * 2 : max;
    if (grown < 8 && max >= 8) grown = 8;
    if (grown < needed) grown = needed;
    void* result = realloc(array, grown * item_size);
    if (result) *capacity = grown;
    return result;
}

static char* copy_string(const char* data, size_t len) {
    if (len == SIZE_MAX) return NULL;
    char* copy = malloc(len + 1);
    if (copy) {
        memcpy(copy, data, len);
        copy[len] = '\0';
    }
    return copy;
}

typedef enum { VALUE_UNBOUND, VALUE_NULL, VALUE_INT, VALUE_TEXT, VALUE_BOOL } ValueType;

/* Text is immutable. Reference counts, including those in result snapshots,
 * are protected by the owning database mutex. */
typedef struct {
    size_t refs;
    size_t len;
    char bytes[];
} Text;

typedef struct {
    ValueType type;
    union {
        int64_t integer;
        Text* text;
    } as;
} Value;

static Text* text_alloc(size_t len) {
    if (len >= SIZE_MAX - sizeof(Text)) return NULL;
    Text* text = malloc(sizeof(Text) + len + 1);
    if (text) {
        text->refs = 1;
        text->len = len;
        text->bytes[len] = '\0';
    }
    return text;
}

static Value retain(Value value) {
    if (value.type == VALUE_TEXT) ++value.as.text->refs;
    return value;
}

static void drop(Value value) {
    if (value.type == VALUE_TEXT && --value.as.text->refs == 0) free(value.as.text);
}

typedef struct {
    char* name;
    ValueType type;
} Column;

typedef struct {
    char* name;
    Column* columns;
    size_t width;
    Value* cells;
    size_t rows;
    size_t capacity; /* in cells */
} Table;

typedef struct {
    Table* tables;
    size_t count;
    size_t capacity;
} Snapshot;

static void table_dispose(Table* table) {
    for (size_t i = 0; i < table->rows * table->width; ++i) drop(table->cells[i]);
    for (size_t i = 0; i < table->width; ++i) free(table->columns[i].name);
    free(table->cells);
    free(table->columns);
    free(table->name);
}

static void snapshot_dispose(Snapshot* snapshot) {
    for (size_t i = 0; i < snapshot->count; ++i) table_dispose(&snapshot->tables[i]);
    free(snapshot->tables);
    *snapshot = (Snapshot){0};
}

static bool table_init(Table* table, const char* name, size_t width) {
    table->name = copy_string(name, strlen(name));
    if (width <= SIZE_MAX / sizeof(Column)) table->columns = calloc(width, sizeof(Column));
    if (!table->name || !table->columns) return false;
    table->width = width;
    return true;
}

static bool column_init(Column* column, const char* name, ValueType type) {
    column->name = copy_string(name, strlen(name));
    column->type = type;
    return column->name != NULL;
}

static bool snapshot_clone(const Snapshot* source, Snapshot* copy) {
    if (!source->count) return true;
    copy->tables = calloc(source->count, sizeof(Table));
    if (!copy->tables) return false;
    copy->capacity = source->count;
    for (size_t i = 0; i < source->count; ++i) {
        const Table* from = &source->tables[i];
        Table* to = &copy->tables[copy->count++];
        if (!table_init(to, from->name, from->width)) return false;
        for (size_t c = 0; c < from->width; ++c) {
            if (!column_init(&to->columns[c], from->columns[c].name, from->columns[c].type)) return false;
        }
        size_t count = from->rows * from->width;
        if (count) {
            to->cells = malloc(count * sizeof(Value));
            if (!to->cells) return false;
            for (size_t c = 0; c < count; ++c) to->cells[c] = retain(from->cells[c]);
            to->capacity = count;
            to->rows = from->rows;
        }
    }
    return true;
}

static Table* snapshot_find(Snapshot* snapshot, const char* name) {
    for (size_t i = 0; i < snapshot->count; ++i) {
        if (strcmp(snapshot->tables[i].name, name) == 0) return &snapshot->tables[i];
    }
    return NULL;
}

static size_t column_find(const Table* table, const char* name) {
    for (size_t i = 0; i < table->width; ++i) {
        if (strcmp(table->columns[i].name, name) == 0) return i;
    }
    return SIZE_MAX;
}

static bool snapshot_add(Snapshot* snapshot, Table table) {
    Table* tables = reserve_array(snapshot->tables, &snapshot->capacity,
                                  snapshot->count + 1, sizeof(Table));
    if (!tables) return false;
    snapshot->tables = tables;
    snapshot->tables[snapshot->count++] = table;
    return true;
}

typedef enum { DB_HANDLE, STMT_HANDLE } HandleKind;

typedef struct Handle {
    int64_t id;
    size_t refs;
    HandleKind kind;
    struct Handle* next;
} Handle;

typedef struct {
    Handle handle;
    SqlMutex mutex;
    SqlCond changed;
    bool closed;
    bool poisoned;
    bool tx_dirty;
    uint64_t owner;
    uint64_t tx_epoch;
    Snapshot committed;
    Snapshot pending;
    int fd;
    int64_t wal_end;
} Db;

typedef enum { CMD_CREATE, CMD_INSERT, CMD_SELECT, CMD_UPDATE, CMD_DELETE, CMD_BEGIN, CMD_COMMIT, CMD_ROLLBACK } Command;
typedef enum { EQ, NE, LT, LE, GT, GE } Comparison;

typedef struct {
    Value literal;
    size_t binding; /* SIZE_MAX for literals */
} Expr;

typedef struct {
    char* name;
    ValueType type;
    Comparison comparison;
    Expr expr;
} Part;

typedef struct {
    Part* items;
    size_t count;
    size_t capacity;
} Parts;

typedef struct {
    int64_t index;
    Value value;
} Binding;

typedef struct {
    Value* cells;
    size_t height;
    size_t width;
    size_t next;
    uint64_t tx_epoch;
    bool on_row;
    bool started;
} Rows;

typedef struct {
    Handle handle;
    Db* db;
    Command command;
    char* table;
    Parts fields;
    Parts where;
    char* order_by;
    bool descending;
    bool if_not_exists;
    uint64_t limit;
    Binding* bindings;
    size_t binding_count;
    size_t binding_capacity;
    const char* bind_error;
    Rows result;
} Stmt;

static void rows_clear(Rows* rows) {
    for (size_t i = 0; i < rows->height * rows->width; ++i) drop(rows->cells[i]);
    free(rows->cells);
    *rows = (Rows){0};
}

static void parts_dispose(Parts parts) {
    for (size_t i = 0; i < parts.count; ++i) {
        free(parts.items[i].name);
        drop(parts.items[i].expr.literal);
    }
    free(parts.items);
}

static void stmt_dispose(Stmt* stmt) {
    parts_dispose(stmt->fields);
    parts_dispose(stmt->where);
    for (size_t i = 0; i < stmt->binding_count; ++i) drop(stmt->bindings[i].value);
    free(stmt->bindings);
    rows_clear(&stmt->result);
    free(stmt->order_by);
    free(stmt->table);
    free(stmt);
}

/* The registry pins objects during calls and prevents stale scalar handles
 * from resolving to a new object. Never hold its mutex while waiting for a
 * database mutex or transaction. */
#define HANDLE_BUCKETS 256
static SqlMutex registry_mutex = SQL_MUTEX_INITIALIZER;
static Handle* registry[HANDLE_BUCKETS];
static int64_t next_handle;
static uint64_t next_thread_token;

static bool register_handle(Handle* handle, HandleKind kind) {
    mutex_lock(&registry_mutex);
    if (next_handle == INT64_MAX) {
        mutex_unlock(&registry_mutex);
        fail("SQL handle space exhausted");
        return false;
    }
    handle->id = ++next_handle;
    handle->refs = 1;
    handle->kind = kind;
    Handle** bucket = &registry[(uint64_t)handle->id % HANDLE_BUCKETS];
    handle->next = *bucket;
    *bucket = handle;
    mutex_unlock(&registry_mutex);
    return true;
}

static Handle* find_handle(int64_t id, HandleKind kind, bool remove) {
    mutex_lock(&registry_mutex);
    Handle** entry = &registry[(uint64_t)id % HANDLE_BUCKETS];
    while (*entry && (*entry)->id != id) entry = &(*entry)->next;
    Handle* found = *entry;
    if (found && found->kind == kind) {
        if (remove) *entry = found->next;
        else ++found->refs;
    } else {
        found = NULL;
        fail(kind == DB_HANDLE ? "invalid database handle" : "invalid statement handle");
    }
    mutex_unlock(&registry_mutex);
    return found;
}

static void release_handle(Handle* handle) {
    mutex_lock(&registry_mutex);
    bool destroy = --handle->refs == 0;
    mutex_unlock(&registry_mutex);
    if (!destroy) return;
    if (handle->kind == DB_HANDLE) {
        Db* db = (Db*)handle;
        sync_destroy(&db->mutex, &db->changed);
        free(db);
    } else {
        Stmt* stmt = (Stmt*)handle;
        Db* db = stmt->db;
        mutex_lock(&db->mutex);
        stmt_dispose(stmt);
        mutex_unlock(&db->mutex);
        release_handle(&db->handle);
    }
}

static bool ensure_thread_token(void) {
    if (thread_token != 0) return true;
    mutex_lock(&registry_mutex);
    if (next_thread_token != UINT64_MAX) thread_token = ++next_thread_token;
    mutex_unlock(&registry_mutex);
    if (thread_token != 0) return true;
    fail("SQL thread token space exhausted");
    return false;
}

/* A WAL record contains a complete committed snapshot. Its checked header
 * stores the payload length, and its footer checksums the snapshot. No work
 * from an open transaction reaches the WAL. All lengths and integers are
 * little-endian, independent of the platform's native types. */
#define WAL_HEADER_SIZE 16
#define WAL_FOOTER_SIZE 8
#define WAL_OVERHEAD (WAL_HEADER_SIZE + WAL_FOOTER_SIZE)

#ifdef _WIN32
static void file_close(int fd) { _close(fd); }

static int file_open(const char* path) {
    int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, NULL, 0);
    if (!count || (size_t)count > SIZE_MAX / sizeof(wchar_t)) {
        fail("invalid WAL path");
        return -1;
    }
    wchar_t* wide = malloc((size_t)count * sizeof(wchar_t));
    if (!wide) {
        fail(out_of_memory);
        return -1;
    }
    HANDLE file = INVALID_HANDLE_VALUE;
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, wide, count)) {
        file = CreateFileW(wide, GENERIC_READ | GENERIC_WRITE,
                           FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_ALWAYS,
                           FILE_ATTRIBUTE_NORMAL, NULL);
    }
    free(wide);
    if (file == INVALID_HANDLE_VALUE) {
        fail("cannot open WAL file");
        return -1;
    }
    OVERLAPPED pos = {0};
    if (GetFileType(file) != FILE_TYPE_DISK ||
        !LockFileEx(file, LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
                    0, MAXDWORD, MAXDWORD, &pos)) {
        CloseHandle(file);
        fail("cannot lock WAL file");
        return -1;
    }
    int fd = _open_osfhandle((intptr_t)file, _O_BINARY | _O_RDWR);
    if (fd < 0) {
        CloseHandle(file);
        fail("cannot open WAL file descriptor");
    }
    return fd;
}

static int64_t file_seek(int fd, int64_t offset, int origin) {
    return _lseeki64(fd, offset, origin);
}

static int file_read(int fd, void* bytes, unsigned len) { return _read(fd, bytes, len); }
static int file_write(int fd, const void* bytes, unsigned len) { return _write(fd, bytes, len); }
static bool file_sync(int fd) { return FlushFileBuffers((HANDLE)_get_osfhandle(fd)) != 0; }
static bool file_truncate(int fd, int64_t size) { return _chsize_s(fd, size) == 0; }

static bool file_sync_creation(const char* path, int fd) {
    (void)path;
    return file_sync(fd);
}
#else
static void file_close(int fd) { close(fd); }

static int file_open(const char* path) {
    int fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC | O_NONBLOCK, 0666);
    if (fd < 0) {
        fail("cannot open WAL file");
        return -1;
    }
    struct stat status;
    if (fstat(fd, &status) != 0 || !S_ISREG(status.st_mode) || flock(fd, LOCK_EX | LOCK_NB) != 0) {
        file_close(fd);
        fail("cannot lock WAL file");
        return -1;
    }
    return fd;
}

static int64_t file_seek(int fd, int64_t offset, int origin) {
    return (int64_t)lseek(fd, (off_t)offset, origin);
}

static int file_read(int fd, void* bytes, unsigned len) { return (int)read(fd, bytes, len); }
static int file_write(int fd, const void* bytes, unsigned len) { return (int)write(fd, bytes, len); }

static bool sync_descriptor(int fd) {
    int status;
    do { status = fsync(fd); } while (status != 0 && errno == EINTR);
    return status == 0;
}

static bool file_sync(int fd) {
    if (!sync_descriptor(fd)) return false;
#ifdef F_FULLFSYNC
    int status;
    do { status = fcntl(fd, F_FULLFSYNC); } while (status != 0 && errno == EINTR);
    return status == 0 || errno == EINVAL || errno == ENOTSUP || errno == ENOTTY;
#else
    return true;
#endif
}

static bool file_truncate(int fd, int64_t size) {
    int status;
    do { status = ftruncate(fd, (off_t)size); } while (status != 0 && errno == EINTR);
    return status == 0;
}

static bool file_sync_creation(const char* path, int fd) {
    char* resolved = realpath(path, NULL);
    if (!resolved) return false;
    char* slash = strrchr(resolved, '/');
    if (slash == resolved) slash[1] = '\0';
    else *slash = '\0';
    int parent = open(resolved, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    free(resolved);
    if (parent < 0) return false;
    bool synced = sync_descriptor(parent) && file_sync(fd);
    file_close(parent);
    return synced;
}
#endif

static bool read_all(int fd, unsigned char* data, size_t len) {
    while (len) {
        unsigned chunk = len > 1048576 ? 1048576 : (unsigned)len;
        int count = file_read(fd, data, chunk);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) return false;
        data += count;
        len -= (size_t)count;
    }
    return true;
}

static bool write_all(int fd, const unsigned char* data, size_t len) {
    while (len) {
        unsigned chunk = len > 1048576 ? 1048576 : (unsigned)len;
        int count = file_write(fd, data, chunk);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) return false;
        data += count;
        len -= (size_t)count;
    }
    return true;
}

static void put_le(unsigned char* dest, size_t width, uint64_t value) {
    for (size_t i = 0; i < width; ++i) {
        dest[i] = (unsigned char)value;
        value >>= 8;
    }
}

static uint64_t get_le(const unsigned char* from, size_t width) {
    uint64_t value = 0;
    while (width) value = (value << 8) | from[--width];
    return value;
}

static int64_t signed_bits(uint64_t bits) {
    if (bits <= INT64_MAX) return (int64_t)bits;
    return INT64_MIN + (int64_t)(bits - (UINT64_C(1) << 63));
}

static uint32_t checksum(const unsigned char* data, size_t len) {
    static const uint32_t nibble[] = {
        0x00000000, 0x1db71064, 0x3b6e20c8, 0x26d930ac,
        0x76dc4190, 0x6b6b51f4, 0x4db26158, 0x5005713c,
        0xedb88320, 0xf00f9344, 0xd6d6a3e8, 0xcb61b38c,
        0x9b64c2b0, 0x86d3d2d4, 0xa00ae278, 0xbdbdf21c,
    };
    uint32_t crc = UINT32_MAX;
    for (size_t i = 0; i < len; ++i) {
        crc ^= data[i];
        crc = nibble[crc & 15] ^ (crc >> 4);
        crc = nibble[crc & 15] ^ (crc >> 4);
    }
    return ~crc;
}

typedef struct {
    unsigned char* data;
    size_t len;
    size_t capacity;
} Buffer;

static bool buffer_append(Buffer* buffer, const void* data, size_t len) {
    if (len == 0) return true;
    if (len > SIZE_MAX - buffer->len) return false;
    unsigned char* grown = reserve_array(buffer->data, &buffer->capacity,
                                         buffer->len + len, 1);
    if (!grown) return false;
    buffer->data = grown;
    memcpy(buffer->data + buffer->len, data, len);
    buffer->len += len;
    return true;
}

static bool buffer_number(Buffer* buffer, uint64_t value, size_t width) {
    unsigned char bytes[8];
    put_le(bytes, width, value);
    return buffer_append(buffer, bytes, width);
}

static bool buffer_string(Buffer* buffer, const char* input, size_t len) {
    return buffer_number(buffer, len, 8) && buffer_append(buffer, input, len);
}

static bool snapshot_encode(const Snapshot* state, Buffer* out) {
    if (!buffer_number(out, state->count, 8)) return false;
    for (size_t t = 0; t < state->count; ++t) {
        const Table* table = &state->tables[t];
        if (!buffer_string(out, table->name, strlen(table->name)) ||
            !buffer_number(out, table->width, 8) ||
            !buffer_number(out, table->rows, 8)) return false;
        for (size_t c = 0; c < table->width; ++c) {
            const Column* col = &table->columns[c];
            if (!buffer_string(out, col->name, strlen(col->name)) ||
                !buffer_number(out, col->type, 1)) return false;
        }
        for (size_t i = 0; i < table->rows * table->width; ++i) {
            Value val = table->cells[i];
            if (!buffer_number(out, val.type != VALUE_NULL, 1)) return false;
            if (val.type == VALUE_NULL) continue;
            if (val.type == VALUE_TEXT) {
                if (!buffer_string(out, val.as.text->bytes, val.as.text->len)) return false;
            } else if (!buffer_number(out, (uint64_t)val.as.integer, val.type == VALUE_BOOL ? 1 : 8)) {
                return false;
            }
        }
    }
    return true;
}

typedef struct {
    const unsigned char* next;
    size_t left;
} Input;

static const unsigned char* input_take(Input* input, uint64_t width) {
    if (width > input->left) {
        fail("invalid WAL snapshot");
        return NULL;
    }
    const unsigned char* data = input->next;
    input->next += (size_t)width;
    input->left -= (size_t)width;
    return data;
}

static bool input_number(Input* input, uint64_t* number, size_t width) {
    const unsigned char* data = input_take(input, width);
    if (!data) return false;
    *number = get_le(data, width);
    return true;
}

static const char* input_string(Input* input, size_t* len) {
    uint64_t size;
    if (!input_number(input, &size, 8)) return NULL;
    const unsigned char* bytes = input_take(input, size);
    if (!bytes) return NULL;
    if (memchr(bytes, 0, (size_t)size)) {
        fail("invalid WAL string");
        return NULL;
    }
    *len = (size_t)size;
    return (const char*)bytes;
}

static char* input_name(Input* input) {
    size_t len;
    const char* data = input_string(input, &len);
    if (!data) return NULL;
    if (!len) {
        fail("invalid WAL identifier");
        return NULL;
    }
    char* name = copy_string(data, len);
    if (!name) fail(out_of_memory);
    return name;
}

static bool decode_cell(Input* input, ValueType type, Value* cell) {
    uint64_t present;
    if (!input_number(input, &present, 1)) return false;
    if (present > 1) {
        fail("invalid WAL value");
        return false;
    }
    if (!present) {
        cell->type = VALUE_NULL;
        return true;
    }
    if (type == VALUE_TEXT) {
        size_t len;
        const char* bytes = input_string(input, &len);
        if (!bytes) return false;
        Text* text = text_alloc(len);
        if (!text) {
            fail(out_of_memory);
            return false;
        }
        memcpy(text->bytes, bytes, len);
        *cell = (Value){.type = VALUE_TEXT, .as.text = text};
        return true;
    }
    uint64_t value;
    if (!input_number(input, &value, type == VALUE_BOOL ? 1 : 8)) return false;
    if (type == VALUE_BOOL && value > 1) {
        fail("invalid WAL boolean");
        return false;
    }
    *cell = (Value){.type = type, .as.integer = signed_bits(value)};
    return true;
}

static bool decode_table(Input* input, Table* table) {
    table->name = input_name(input);
    uint64_t width, rows;
    if (!table->name || !input_number(input, &width, 8) || !input_number(input, &rows, 8)) {
        return false;
    }
    /* Each column consumes at least 10 bytes. Each cell consumes at least 1. */
    if (!width || width > input->left / 10 || width > SIZE_MAX / sizeof(Column) ||
        rows > input->left / width || rows * width > SIZE_MAX / sizeof(Value)) {
        fail("invalid WAL table dimensions");
        return false;
    }
    table->columns = calloc((size_t)width, sizeof(Column));
    if (!table->columns) {
        fail(out_of_memory);
        return false;
    }
    table->width = (size_t)width;
    for (size_t c = 0; c < table->width; ++c) {
        Column* col = &table->columns[c];
        col->name = input_name(input);
        uint64_t type;
        if (!col->name || !input_number(input, &type, 1)) return false;
        if (type != VALUE_INT && type != VALUE_TEXT && type != VALUE_BOOL) {
            fail("invalid WAL column type");
            return false;
        }
        col->type = (ValueType)type;
    }
    size_t count = (size_t)rows * table->width;
    if (count > input->left) {
        fail("invalid WAL row count");
        return false;
    }
    if (count) {
        table->cells = calloc(count, sizeof(Value));
        if (!table->cells) {
            fail(out_of_memory);
            return false;
        }
        table->capacity = count;
        table->rows = (size_t)rows;
        for (size_t i = 0; i < count; ++i) {
            if (!decode_cell(input, table->columns[i % table->width].type, &table->cells[i])) {
                return false;
            }
        }
    }
    return true;
}

static bool snapshot_decode(const Buffer* bytes, Snapshot* state) {
    Input input = {bytes->data, bytes->len};
    uint64_t count;
    if (!input_number(&input, &count, 8)) return false;
    if (count > input.left / 35 || count > SIZE_MAX / sizeof(Table)) {
        fail("invalid WAL table count");
        return false;
    }
    if (count) {
        state->tables = calloc((size_t)count, sizeof(Table));
        if (!state->tables) {
            fail(out_of_memory);
            return false;
        }
        state->capacity = (size_t)count;
    }
    for (uint64_t i = 0; i < count; ++i) {
        if (!decode_table(&input, &state->tables[state->count++])) return false;
    }
    if (input.left) {
        fail("unexpected bytes in WAL snapshot");
        return false;
    }
    return true;
}

static bool wal_replay(Db* db, int64_t size, Buffer* latest) {
    if (file_seek(db->fd, 0, SEEK_SET) != 0) {
        fail("cannot seek WAL file");
        return false;
    }
    while (size - db->wal_end >= WAL_HEADER_SIZE) {
        unsigned char header[WAL_HEADER_SIZE];
        if (!read_all(db->fd, header, sizeof(header))) {
            fail("cannot read WAL header");
            return false;
        }
        if (memcmp(header, "KSL1", 4) != 0 || checksum(header, 12) != get_le(header + 12, 4)) {
            fail("invalid WAL header or checksum");
            return false;
        }
        uint64_t len = get_le(header + 4, 8);
        int64_t remaining = size - db->wal_end;
        if (remaining < WAL_OVERHEAD || len > (uint64_t)(remaining - WAL_OVERHEAD)) break;
        if (len < 8 || len > SIZE_MAX) {
            fail("invalid WAL snapshot size");
            return false;
        }
        unsigned char* data = reserve_array(latest->data, &latest->capacity, (size_t)len, 1);
        if (!data) {
            fail(out_of_memory);
            return false;
        }
        latest->data = data;
        latest->len = (size_t)len;
        unsigned char footer[WAL_FOOTER_SIZE];
        if (!read_all(db->fd, data, latest->len) || !read_all(db->fd, footer, sizeof(footer))) {
            fail("cannot read WAL snapshot");
            return false;
        }
        if (memcmp(footer + 4, "DONE", 4) != 0 || checksum(data, latest->len) != get_le(footer, 4)) {
            fail("invalid WAL snapshot checksum");
            return false;
        }
        db->wal_end += WAL_OVERHEAD + (int64_t)len;
    }
    if (latest->len && !snapshot_decode(latest, &db->committed)) return false;
    if (db->wal_end != size &&
        (!file_truncate(db->fd, db->wal_end) || !file_sync(db->fd))) {
        fail("cannot discard incomplete WAL tail");
        return false;
    }
    return true;
}

static bool wal_open(Db* db, const char* path) {
    db->fd = file_open(path);
    if (db->fd < 0) return false;
    int64_t size = file_seek(db->fd, 0, SEEK_END);
    if (size < 0 || (size == 0 && !file_sync_creation(path, db->fd))) {
        fail("cannot prepare WAL file");
        return false;
    }
    Buffer latest = {0};
    bool recovered = wal_replay(db, size, &latest);
    free(latest.data);
    return recovered;
}

static bool wal_append(Db* db, const Snapshot* state) {
    Buffer payload = {0};
    if (!snapshot_encode(state, &payload)) {
        free(payload.data);
        fail(out_of_memory);
        return false;
    }
    if (db->wal_end > INT64_MAX - WAL_OVERHEAD ||
        payload.len > (uint64_t)(INT64_MAX - WAL_OVERHEAD - db->wal_end)) {
        free(payload.data);
        fail("WAL file is too large");
        return false;
    }
    unsigned char header[WAL_HEADER_SIZE];
    memcpy(header, "KSL1", 4);
    put_le(header + 4, 8, payload.len);
    put_le(header + 12, 4, checksum(header, 12));
    unsigned char footer[WAL_FOOTER_SIZE];
    put_le(footer, 4, checksum(payload.data, payload.len));
    memcpy(footer + 4, "DONE", 4);

    /* Flush the checked snapshot before appending its commit footer. A
     * crash before the footer is written leaves a recoverable short frame. */
    bool written = file_seek(db->fd, db->wal_end, SEEK_SET) == db->wal_end &&
                   write_all(db->fd, header, sizeof(header)) &&
                   write_all(db->fd, payload.data, payload.len) && file_sync(db->fd) &&
                   write_all(db->fd, footer, sizeof(footer)) && file_sync(db->fd);
    free(payload.data);
    if (written) {
        db->wal_end += WAL_OVERHEAD + (int64_t)payload.len;
        return true;
    }
    if (!file_truncate(db->fd, db->wal_end) || !file_sync(db->fd)) {
        db->poisoned = true;
        fail("WAL commit failed and its outcome is uncertain; reopen the database");
    } else {
        fail("cannot write or sync WAL commit");
    }
    return false;
}

typedef struct {
    const char* next;
    Stmt* stmt;
    int64_t highest_parameter;
} Parser;

static bool ident_start(unsigned char ch) {
    return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || ch == '_';
}

static bool digit(unsigned char ch) { return ch >= '0' && ch <= '9'; }
static bool ident_char(unsigned char ch) { return ident_start(ch) || digit(ch); }

static char ascii_lower(char ch) {
    return ch >= 'A' && ch <= 'Z' ? (char)(ch + ('a' - 'A')) : ch;
}

static void whitespace(Parser* p) {
    while (*p->next == ' ' || (*p->next >= '\t' && *p->next <= '\r')) ++p->next;
}

static bool token(Parser* p, char ch) {
    whitespace(p);
    if (*p->next != ch) return false;
    ++p->next;
    return true;
}

static bool expect(Parser* p, char ch, const char* error) {
    if (token(p, ch)) return true;
    fail(error);
    return false;
}

static bool keyword(Parser* p, const char* word) {
    whitespace(p);
    const char* cursor = p->next;
    while (*word && ascii_lower(*cursor) == *word) {
        ++word;
        ++cursor;
    }
    if (*word || ident_char((unsigned char)*cursor)) return false;
    p->next = cursor;
    return true;
}

static bool expect_word(Parser* p, const char* word, const char* error) {
    if (keyword(p, word)) return true;
    fail(error);
    return false;
}

static char* parse_name(Parser* p) {
    whitespace(p);
    const char* start = p->next;
    if (!ident_start((unsigned char)*p->next)) {
        fail("expected SQL identifier");
        return NULL;
    }
    do { ++p->next; } while (ident_char((unsigned char)*p->next));
    size_t len = (size_t)(p->next - start);
    char* name = copy_string(start, len);
    if (!name) {
        fail(out_of_memory);
        return NULL;
    }
    for (size_t i = 0; i < len; ++i) name[i] = ascii_lower(name[i]);
    return name;
}

static bool parse_digits(Parser* p, uint64_t max, uint64_t* value) {
    if (!digit((unsigned char)*p->next)) {
        fail("expected decimal digits");
        return false;
    }
    uint64_t number = 0;
    do {
        unsigned d = (unsigned)(*p->next++ - '0');
        if (number > (max - d) / 10) {
            fail("SQL integer is out of range");
            return false;
        }
        number = number * 10 + d;
    } while (digit((unsigned char)*p->next));
    if (ident_char((unsigned char)*p->next)) {
        fail("invalid SQL number");
        return false;
    }
    *value = number;
    return true;
}

static bool parse_text(Parser* p, Value* value) {
    const char* start = p->next;
    size_t len = 0;
    for (;;) {
        char ch = *p->next++;
        if (ch == '\0') {
            fail("unterminated SQL text literal");
            return false;
        }
        if (ch == '\'') {
            if (*p->next != '\'') break;
            ++p->next;
        }
        ++len;
    }
    Text* text = text_alloc(len);
    if (!text) {
        fail(out_of_memory);
        return false;
    }
    for (size_t i = 0; i < len; ++i) {
        char ch = *start++;
        text->bytes[i] = ch;
        if (ch == '\'') ++start;
    }
    *value = (Value){.type = VALUE_TEXT, .as.text = text};
    return true;
}

static size_t find_binding(const Stmt* stmt, int64_t index) {
    for (size_t i = 0; i < stmt->binding_count; ++i) {
        if (stmt->bindings[i].index == index) return i;
    }
    return SIZE_MAX;
}

static bool parse_parameter(Parser* p, Expr* expr, char marker) {
    uint64_t index;
    if (marker == '?') {
        if (p->highest_parameter == INT64_MAX) {
            fail("SQL parameter index is out of range");
            return false;
        }
        index = (uint64_t)p->highest_parameter + 1;
    } else {
        if (!parse_digits(p, INT64_MAX, &index)) return false;
        if (!index) {
            fail("SQL parameter indexes start at 1");
            return false;
        }
    }
    if (index > (uint64_t)p->highest_parameter) p->highest_parameter = (int64_t)index;
    Stmt* stmt = p->stmt;
    size_t slot = find_binding(stmt, (int64_t)index);
    if (slot == SIZE_MAX) {
        Binding* grown = reserve_array(stmt->bindings, &stmt->binding_capacity,
                                       stmt->binding_count + 1, sizeof(Binding));
        if (!grown) {
            fail(out_of_memory);
            return false;
        }
        stmt->bindings = grown;
        slot = stmt->binding_count++;
        grown[slot] = (Binding){.index = (int64_t)index};
    }
    expr->binding = slot;
    return true;
}

static bool parse_expr(Parser* p, Expr* expr) {
    whitespace(p);
    expr->binding = SIZE_MAX;
    char ch = *p->next;
    if (ch == '?' || ch == '$') {
        ++p->next;
        return parse_parameter(p, expr, ch);
    }
    if (token(p, '\'')) return parse_text(p, &expr->literal);
    if (keyword(p, "null")) {
        expr->literal.type = VALUE_NULL;
        return true;
    }
    if (keyword(p, "true")) {
        expr->literal = (Value){.type = VALUE_BOOL, .as.integer = 1};
        return true;
    }
    if (keyword(p, "false")) {
        expr->literal.type = VALUE_BOOL;
        return true;
    }
    bool negative = ch == '-';
    if (negative || ch == '+') ++p->next;
    uint64_t magnitude;
    if (!parse_digits(p, (uint64_t)INT64_MAX + negative, &magnitude)) return false;
    uint64_t bits = negative ? UINT64_C(0) - magnitude : magnitude;
    expr->literal = (Value){.type = VALUE_INT, .as.integer = signed_bits(bits)};
    return true;
}

static Part* add_part(Parts* parts) {
    Part* grown = reserve_array(parts->items, &parts->capacity,
                                parts->count + 1, sizeof(Part));
    if (!grown) {
        fail(out_of_memory);
        return NULL;
    }
    parts->items = grown;
    Part* part = &grown[parts->count++];
    *part = (Part){0};
    return part;
}

static bool parse_column(Parser* p, Part* part) {
    part->name = parse_name(p);
    return part->name != NULL;
}

static bool parse_create(Parser* p) {
    Stmt* stmt = p->stmt;
    if (!expect_word(p, "table", "expected TABLE after CREATE")) return false;
    if (keyword(p, "if")) {
        if (!expect_word(p, "not", "expected NOT after IF") ||
            !expect_word(p, "exists", "expected EXISTS after IF NOT")) return false;
        stmt->if_not_exists = true;
    }
    stmt->table = parse_name(p);
    if (!stmt->table || !expect(p, '(', "expected column definitions")) return false;
    do {
        Part* field = add_part(&stmt->fields);
        if (!field || !parse_column(p, field)) return false;
        if (keyword(p, "int")) field->type = VALUE_INT;
        else if (keyword(p, "text")) field->type = VALUE_TEXT;
        else if (keyword(p, "bool")) field->type = VALUE_BOOL;
        else {
            fail("expected INT, TEXT, or BOOL");
            return false;
        }
        for (size_t i = 0; i + 1 < stmt->fields.count; ++i) {
            if (strcmp(stmt->fields.items[i].name, field->name) == 0) {
                fail("duplicate column name");
                return false;
            }
        }
    } while (token(p, ','));
    return expect(p, ')', "expected ')' after column definitions");
}

static bool parse_projection(Parser* p) {
    do {
        Part* field = add_part(&p->stmt->fields);
        if (!field || !parse_column(p, field)) return false;
    } while (token(p, ','));
    return true;
}

static bool parse_insert(Parser* p) {
    Stmt* stmt = p->stmt;
    if (!expect_word(p, "into", "expected INTO after INSERT")) return false;
    stmt->table = parse_name(p);
    if (!stmt->table) return false;
    bool named = token(p, '(');
    if (named && (!parse_projection(p) || !expect(p, ')', "expected ')' after columns"))) {
        return false;
    }
    if (!expect_word(p, "values", "expected VALUES after INSERT target") ||
        !expect(p, '(', "expected '(' after VALUES")) return false;
    size_t count = 0;
    do {
        if (named && count >= stmt->fields.count) {
            fail("too many INSERT values");
            return false;
        }
        Part* field = named ? &stmt->fields.items[count] : add_part(&stmt->fields);
        if (!field || !parse_expr(p, &field->expr)) return false;
        ++count;
    } while (token(p, ','));
    if (count != stmt->fields.count) {
        fail("too few INSERT values");
        return false;
    }
    return expect(p, ')', "expected ')' after INSERT values");
}

static bool parse_comparison(Parser* p, Comparison* comparison) {
    whitespace(p);
    const char* op = p->next;
    switch (*op) {
        case '=': *comparison = EQ; break;
        case '!':
            if (op[1] != '=') goto invalid;
            *comparison = NE;
            ++p->next;
            break;
        case '<':
            *comparison = LT;
            if (op[1] == '=') { *comparison = LE; ++p->next; }
            if (op[1] == '>') { *comparison = NE; ++p->next; }
            break;
        case '>':
            *comparison = GT;
            if (op[1] == '=') { *comparison = GE; ++p->next; }
            break;
        default: goto invalid;
    }
    ++p->next;
    return true;

invalid:
    fail("expected SQL comparison operator");
    return false;
}

static bool parse_where(Parser* p) {
    if (!keyword(p, "where")) return true;
    do {
        Part* field = add_part(&p->stmt->where);
        if (!field || !parse_column(p, field) || !parse_comparison(p, &field->comparison) ||
            !parse_expr(p, &field->expr)) return false;
    } while (keyword(p, "and"));
    return true;
}

static bool parse_select(Parser* p) {
    Stmt* stmt = p->stmt;
    if (!token(p, '*') && !parse_projection(p)) return false;
    if (!expect_word(p, "from", "expected FROM after SELECT columns")) return false;
    stmt->table = parse_name(p);
    if (!stmt->table || !parse_where(p)) return false;
    if (keyword(p, "order")) {
        if (!expect_word(p, "by", "expected BY after ORDER")) return false;
        stmt->order_by = parse_name(p);
        if (!stmt->order_by) return false;
        if (keyword(p, "desc")) stmt->descending = true;
        else keyword(p, "asc");
    }
    if (keyword(p, "limit")) {
        whitespace(p);
        return parse_digits(p, INT64_MAX, &stmt->limit);
    }
    return true;
}

static bool parse_update(Parser* p) {
    Stmt* stmt = p->stmt;
    stmt->table = parse_name(p);
    if (!stmt->table || !expect_word(p, "set", "expected SET after UPDATE table")) return false;
    do {
        Part* field = add_part(&stmt->fields);
        if (!field || !parse_column(p, field) || !expect(p, '=', "expected '=' in UPDATE") ||
            !parse_expr(p, &field->expr)) return false;
    } while (token(p, ','));
    return parse_where(p);
}

static bool parse_delete(Parser* p) {
    if (!expect_word(p, "from", "expected FROM after DELETE")) return false;
    p->stmt->table = parse_name(p);
    return p->stmt->table && parse_where(p);
}

static bool parse_sql(Stmt* stmt, const char* sql) {
    static const struct {
        const char* verb;
        Command command;
        bool (*parse_body)(Parser*);
    } commands[] = {
        {"create", CMD_CREATE, parse_create}, {"insert", CMD_INSERT, parse_insert},
        {"select", CMD_SELECT, parse_select}, {"update", CMD_UPDATE, parse_update},
        {"delete", CMD_DELETE, parse_delete}, {"begin", CMD_BEGIN, NULL},
        {"commit", CMD_COMMIT, NULL}, {"rollback", CMD_ROLLBACK, NULL},
    };
    Parser p = {.next = sql, .stmt = stmt};
    stmt->limit = UINT64_MAX;
    for (size_t i = 0; i < sizeof(commands) / sizeof(commands[0]); ++i) {
        if (!keyword(&p, commands[i].verb)) continue;
        stmt->command = commands[i].command;
        if (commands[i].parse_body && !commands[i].parse_body(&p)) return false;
        if (!commands[i].parse_body) keyword(&p, "transaction");
        token(&p, ';');
        whitespace(&p);
        if (*p.next == '\0') return true;
        fail("unexpected SQL after statement");
        return false;
    }
    fail("unsupported SQL statement");
    return false;
}

typedef struct {
    size_t column;
    Value value;
    Comparison comparison;
} Resolved;

static int64_t resolve_column(const Table* table, const char* name, size_t* column) {
    *column = column_find(table, name);
    if (*column == SIZE_MAX) return fail("unknown column");
    return 0;
}

static bool resolve_parts(const Stmt* stmt, const Table* table, const Parts* parts,
                          bool assignments, Resolved** out) {
    if (!parts->count) return true;
    Resolved* resolved = calloc(parts->count, sizeof(Resolved));
    if (!resolved) {
        fail(out_of_memory);
        return false;
    }
    *out = resolved;
    for (size_t i = 0; i < parts->count; ++i) {
        const Part* part = &parts->items[i];
        size_t column = i;
        if (part->name && resolve_column(table, part->name, &column) < 0) return false;
        if (assignments && part->name) {
            for (size_t prev = 0; prev < i; ++prev) {
                if (resolved[prev].column == column) {
                    fail("duplicate target column");
                    return false;
                }
            }
        }
        Value value = part->expr.binding == SIZE_MAX
                    ? part->expr.literal : stmt->bindings[part->expr.binding].value;
        ValueType type = table->columns[column].type;
        if (type == VALUE_BOOL && value.type == VALUE_INT && part->expr.binding != SIZE_MAX &&
            (value.as.integer == 0 || value.as.integer == 1)) value.type = VALUE_BOOL;
        if (value.type != type && value.type != VALUE_NULL) {
            fail("value does not match SQL column type");
            return false;
        }
        resolved[i] = (Resolved){column, value, part->comparison};
    }
    return true;
}

static int compare_values(Value a, Value b) {
    if (a.type == VALUE_NULL || b.type == VALUE_NULL) {
        return (b.type == VALUE_NULL) - (a.type == VALUE_NULL);
    }
    if (a.type == VALUE_TEXT) {
        int order = strcmp(a.as.text->bytes, b.as.text->bytes);
        return (order > 0) - (order < 0);
    }
    return (a.as.integer > b.as.integer) - (a.as.integer < b.as.integer);
}

static bool compare_matches(int order, Comparison comparison) {
    switch (comparison) {
        case EQ: return order == 0;
        case NE: return order != 0;
        case LT: return order < 0;
        case LE: return order <= 0;
        case GT: return order > 0;
        case GE: return order >= 0;
    }
    return false;
}

static bool row_matches(const Value* row, const Resolved* where, size_t count) {
    for (size_t i = 0; i < count; ++i) {
        Value value = row[where[i].column];
        Value expected = where[i].value;
        if (value.type == VALUE_NULL || expected.type == VALUE_NULL ||
            !compare_matches(compare_values(value, expected), where[i].comparison)) return false;
    }
    return true;
}

static int64_t create_table(Snapshot* state, const Stmt* stmt) {
    if (snapshot_find(state, stmt->table)) {
        return stmt->if_not_exists ? 0 : fail("table already exists");
    }
    Table table = {0};
    if (table_init(&table, stmt->table, stmt->fields.count)) {
        size_t i = 0;
        for (; i < table.width; ++i) {
            const Part* field = &stmt->fields.items[i];
            if (!column_init(&table.columns[i], field->name, field->type)) break;
        }
        if (i == table.width && snapshot_add(state, table)) return 0;
    }
    table_dispose(&table);
    return fail(out_of_memory);
}

static int64_t insert_row(Table* table, const Stmt* stmt, const Resolved* fields) {
    if (table->rows == INT64_MAX || table->rows + 1 > SIZE_MAX / table->width) {
        return fail("too many rows");
    }
    Value* cells = reserve_array(table->cells, &table->capacity,
                                 (table->rows + 1) * table->width, sizeof(Value));
    if (!cells) return fail(out_of_memory);
    table->cells = cells;
    Value* row = cells + table->rows * table->width;
    for (size_t i = 0; i < table->width; ++i) row[i] = (Value){.type = VALUE_NULL};
    for (size_t i = 0; i < stmt->fields.count; ++i) {
        row[fields[i].column] = retain(fields[i].value);
    }
    ++table->rows;
    return 1;
}

static int64_t update_rows(Table* table, const Stmt* stmt, const Resolved* fields,
                           const Resolved* where) {
    int64_t affected = 0;
    for (size_t i = 0; i < table->rows; ++i) {
        Value* row = table->cells + i * table->width;
        if (!row_matches(row, where, stmt->where.count)) continue;
        for (size_t j = 0; j < stmt->fields.count; ++j) {
            Value* cell = &row[fields[j].column];
            Value replacement = retain(fields[j].value);
            drop(*cell);
            *cell = replacement;
        }
        ++affected;
    }
    return affected;
}

static int64_t delete_rows(Table* table, const Stmt* stmt, const Resolved* where) {
    size_t kept = 0;
    for (size_t i = 0; i < table->rows; ++i) {
        Value* row = table->cells + i * table->width;
        if (row_matches(row, where, stmt->where.count)) {
            for (size_t c = 0; c < table->width; ++c) drop(row[c]);
        } else {
            if (kept != i) {
                memcpy(table->cells + kept * table->width, row, table->width * sizeof(Value));
            }
            ++kept;
        }
    }
    int64_t affected = (int64_t)(table->rows - kept);
    table->rows = kept;
    return affected;
}

static int64_t mutate(Snapshot* state, const Stmt* stmt) {
    if (stmt->command == CMD_CREATE) return create_table(state, stmt);
    Table* table = snapshot_find(state, stmt->table);
    if (!table) return fail("unknown table");
    if (stmt->command == CMD_INSERT && !stmt->fields.items[0].name &&
        stmt->fields.count != table->width) return fail("INSERT needs one value per column");

    Resolved* fields = NULL;
    Resolved* where = NULL;
    int64_t affected = -1;
    if (resolve_parts(stmt, table, &stmt->fields, true, &fields) &&
        resolve_parts(stmt, table, &stmt->where, false, &where)) {
        switch (stmt->command) {
            case CMD_INSERT: affected = insert_row(table, stmt, fields); break;
            case CMD_UPDATE: affected = update_rows(table, stmt, fields, where); break;
            case CMD_DELETE: affected = delete_rows(table, stmt, where); break;
            default: break;
        }
    }
    free(fields);
    free(where);
    return affected;
}

typedef struct {
    const Value* row;
    Value key;
} Match;

static int compare_matches_asc(const void* a, const void* b) {
    const Match* first = a;
    const Match* second = b;
    int order = compare_values(first->key, second->key);
    if (order != 0) return order;
    return (first->row > second->row) - (first->row < second->row);
}

static int compare_matches_desc(const void* a, const void* b) {
    const Match* first = a;
    const Match* second = b;
    int order = compare_values(second->key, first->key);
    if (order != 0) return order;
    return (first->row > second->row) - (first->row < second->row);
}

static bool select_rows(Stmt* stmt, const Table* table, const size_t* projection,
                        const Resolved* where, size_t order) {
    Match* matches = NULL;
    size_t count = 0;
    size_t capacity = 0;
    if (stmt->limit) {
        for (size_t i = 0; i < table->rows; ++i) {
            const Value* row = table->cells + i * table->width;
            if (!row_matches(row, where, stmt->where.count)) continue;
            Match* grown = reserve_array(matches, &capacity, count + 1, sizeof(Match));
            if (!grown) {
                free(matches);
                fail(out_of_memory);
                return false;
            }
            matches = grown;
            matches[count++] = (Match){.row = row};
            if (order != SIZE_MAX) matches[count - 1].key = row[order];
            else if (count == stmt->limit) break;
        }
    }
    if (order != SIZE_MAX && count > 1) {
        qsort(matches, count, sizeof(Match),
              stmt->descending ? compare_matches_desc : compare_matches_asc);
    }
    if (stmt->limit < count) count = (size_t)stmt->limit;

    Rows result = {
        .width = projection ? stmt->fields.count : table->width,
        .height = count,
        .tx_epoch = stmt->db->owner ? stmt->db->tx_epoch : 0,
        .started = true,
    };
    if (count) {
        if (count <= SIZE_MAX / sizeof(Value) / result.width) {
            result.cells = malloc(count * result.width * sizeof(Value));
        }
        if (!result.cells) {
            free(matches);
            fail(out_of_memory);
            return false;
        }
        for (size_t r = 0; r < count; ++r) {
            for (size_t c = 0; c < result.width; ++c) {
                size_t column = projection ? projection[c] : c;
                result.cells[r * result.width + c] = retain(matches[r].row[column]);
            }
        }
    }
    free(matches);
    stmt->result = result;
    return true;
}

static int64_t select_from(Snapshot* state, Stmt* stmt) {
    const Table* table = snapshot_find(state, stmt->table);
    if (!table) return fail("unknown table");
    size_t order = SIZE_MAX;
    if (stmt->order_by && resolve_column(table, stmt->order_by, &order) < 0) return -1;
    size_t* projection = NULL;
    if (stmt->fields.count) {
        projection = malloc(stmt->fields.count * sizeof(size_t));
        if (!projection) return fail(out_of_memory);
        for (size_t i = 0; i < stmt->fields.count; ++i) {
            if (resolve_column(table, stmt->fields.items[i].name, &projection[i]) < 0) {
                free(projection);
                return -1;
            }
        }
    }
    Resolved* where = NULL;
    bool selected = resolve_parts(stmt, table, &stmt->where, false, &where) &&
                    select_rows(stmt, table, projection, where, order);
    free(where);
    free(projection);
    return selected ? 0 : -1;
}

static bool wait_for_lease(Db* db) {
    while (!db->closed && db->owner && db->owner != thread_token) {
        cond_wait(&db->changed, &db->mutex);
    }
    if (db->closed) {
        fail("database is closed");
        return false;
    }
    if (db->poisoned) {
        fail("WAL outcome is uncertain; reopen the database");
        return false;
    }
    return true;
}

static int64_t begin_locked(Db* db) {
    if (!wait_for_lease(db)) return -1;
    if (db->owner) return fail("transaction already active");
    if (db->tx_epoch == UINT64_MAX) return fail("transaction counter exhausted");
    if (!ensure_thread_token()) return -1;
    db->owner = thread_token;
    ++db->tx_epoch;
    return 0;
}

static void snapshot_publish(Db* db, Snapshot* state) {
    snapshot_dispose(&db->committed);
    db->committed = *state;
    *state = (Snapshot){0};
}

static int64_t finish_locked(Db* db, bool commit) {
    if (db->closed) return fail("database is closed");
    if (!db->owner || db->owner != thread_token) return fail("no transaction owned by this thread");
    if (commit) {
        if (db->poisoned) return fail("WAL outcome is uncertain; reopen the database");
        if (db->tx_dirty) {
            if (db->fd >= 0 && !wal_append(db, &db->pending)) return -1;
            snapshot_publish(db, &db->pending);
        }
    } else {
        snapshot_dispose(&db->pending);
    }
    db->tx_dirty = false;
    db->owner = 0;
    cond_wake_all(&db->changed);
    return 0;
}

static int64_t execute_locked(Stmt* stmt) {
    Db* db = stmt->db;
    if (stmt->bind_error) return fail(stmt->bind_error);
    for (size_t i = 0; i < stmt->binding_count; ++i) {
        if (stmt->bindings[i].value.type == VALUE_UNBOUND) return fail("unbound SQL parameter");
    }
    Snapshot* visible = db->tx_dirty ? &db->pending : &db->committed;
    if (stmt->command == CMD_SELECT) return select_from(visible, stmt);
    if (db->tx_dirty || (!db->owner && db->fd < 0)) return mutate(visible, stmt);

    /* Start copying only on the first mutation of an explicit transaction.
     * For file autocommit, keep the old snapshot until the record is durable. */
    Snapshot staged = {0};
    int64_t affected = -1;
    if (snapshot_clone(visible, &staged)) {
        affected = mutate(&staged, stmt);
        if (affected > 0 || (affected == 0 && staged.count != visible->count)) {
            if (db->owner) {
                db->pending = staged;
                staged = (Snapshot){0};
                db->tx_dirty = true;
            } else if (wal_append(db, &staged)) {
                snapshot_publish(db, &staged);
            } else {
                affected = -1;
            }
        }
    } else {
        fail(out_of_memory);
    }
    snapshot_dispose(&staged);
    return affected;
}

int64_t keel_sql_open(const char* path) {
    last_error = NULL;
    if (!path || !*path) {
        fail("database path is empty");
        return 0;
    }
    Db* db = calloc(1, sizeof(Db));
    if (!db) {
        fail(out_of_memory);
        return 0;
    }
    db->fd = -1;
    if (!sync_init(&db->mutex, &db->changed)) {
        free(db);
        fail("cannot initialize database lock");
        return 0;
    }
    if ((strcmp(path, ":memory:") == 0 || wal_open(db, path)) &&
        register_handle(&db->handle, DB_HANDLE)) return db->handle.id;

    if (db->fd >= 0) file_close(db->fd);
    snapshot_dispose(&db->committed);
    sync_destroy(&db->mutex, &db->changed);
    free(db);
    return 0;
}

void keel_sql_close(int64_t id) {
    last_error = NULL;
    Db* db = (Db*)find_handle(id, DB_HANDLE, true);
    if (!db) return;
    mutex_lock(&db->mutex);
    db->closed = true;
    cond_wake_all(&db->changed);
    if (db->fd >= 0) file_close(db->fd);
    snapshot_dispose(&db->pending);
    snapshot_dispose(&db->committed);
    mutex_unlock(&db->mutex);
    release_handle(&db->handle);
}

static int64_t transaction(int64_t id, Command command) {
    last_error = NULL;
    Db* db = (Db*)find_handle(id, DB_HANDLE, false);
    if (!db) return -1;
    mutex_lock(&db->mutex);
    int64_t result = command == CMD_BEGIN ? begin_locked(db) : finish_locked(db, command == CMD_COMMIT);
    mutex_unlock(&db->mutex);
    release_handle(&db->handle);
    return result;
}

int64_t keel_sql_begin(int64_t db) { return transaction(db, CMD_BEGIN); }
int64_t keel_sql_commit(int64_t db) { return transaction(db, CMD_COMMIT); }
int64_t keel_sql_rollback(int64_t db) { return transaction(db, CMD_ROLLBACK); }

int64_t keel_sql_stmt_prepare(int64_t id, const char* sql) {
    last_error = NULL;
    if (!sql) {
        fail("SQL text is missing");
        return 0;
    }
    Db* db = (Db*)find_handle(id, DB_HANDLE, false);
    if (!db) return 0;
    int64_t prepared = 0;
    mutex_lock(&db->mutex);
    if (db->closed) {
        fail("database is closed");
    } else {
        Stmt* stmt = calloc(1, sizeof(Stmt));
        if (!stmt) {
            fail(out_of_memory);
        } else {
            stmt->db = db;
            if (parse_sql(stmt, sql) && register_handle(&stmt->handle, STMT_HANDLE)) {
                prepared = stmt->handle.id;
            } else {
                stmt_dispose(stmt);
            }
        }
    }
    mutex_unlock(&db->mutex);
    if (!prepared) release_handle(&db->handle);
    return prepared;
}

static Stmt* lock_stmt(int64_t id) {
    last_error = NULL;
    Stmt* stmt = (Stmt*)find_handle(id, STMT_HANDLE, false);
    if (stmt) mutex_lock(&stmt->db->mutex);
    return stmt;
}

static void unlock_stmt(Stmt* stmt) {
    mutex_unlock(&stmt->db->mutex);
    release_handle(&stmt->handle);
}

static void stmt_bind(int64_t id, int64_t index, ValueType type, int64_t integer,
                      const char* bytes) {
    Stmt* stmt = lock_stmt(id);
    if (!stmt) return;
    if (wait_for_lease(stmt->db)) {
        size_t slot = find_binding(stmt, index);
        stmt->bind_error = NULL;
        if (slot == SIZE_MAX) {
            stmt->bind_error = "unknown SQL parameter index";
        } else {
            Value* value = &stmt->bindings[slot].value;
            Value next = {0};
            if (type == VALUE_INT) {
                next = (Value){.type = VALUE_INT, .as.integer = integer};
            } else if (!bytes) {
                stmt->bind_error = "TEXT parameter is missing";
            } else {
                size_t len = strlen(bytes);
                Text* text = text_alloc(len);
                if (text) {
                    memcpy(text->bytes, bytes, len);
                    next = (Value){.type = VALUE_TEXT, .as.text = text};
                } else {
                    stmt->bind_error = out_of_memory;
                }
            }
            drop(*value);
            *value = next;
        }
        rows_clear(&stmt->result);
        last_error = stmt->bind_error;
    }
    unlock_stmt(stmt);
}

void keel_sql_stmt_bind_i64(int64_t stmt, int64_t idx, int64_t val) {
    stmt_bind(stmt, idx, VALUE_INT, val, NULL);
}

void keel_sql_stmt_bind_text(int64_t stmt, int64_t idx, const char* val) {
    stmt_bind(stmt, idx, VALUE_TEXT, 0, val);
}

int64_t keel_sql_stmt_exec(int64_t id) {
    Stmt* stmt = lock_stmt(id);
    if (!stmt) return -1;
    int64_t affected = -1;
    if (stmt->bind_error) {
        fail(stmt->bind_error);
    } else if (stmt->command == CMD_BEGIN) {
        affected = begin_locked(stmt->db);
    } else if (stmt->command == CMD_COMMIT || stmt->command == CMD_ROLLBACK) {
        affected = finish_locked(stmt->db, stmt->command == CMD_COMMIT);
    } else if (wait_for_lease(stmt->db)) {
        rows_clear(&stmt->result);
        affected = execute_locked(stmt);
    }
    unlock_stmt(stmt);
    return affected;
}

static bool cursor_current(const Stmt* stmt) {
    uint64_t epoch = stmt->result.tx_epoch;
    if (!epoch || (stmt->db->owner && stmt->db->tx_epoch == epoch)) return true;
    fail("SELECT cursor's transaction has ended");
    return false;
}

int64_t keel_sql_stmt_step(int64_t id) {
    Stmt* stmt = lock_stmt(id);
    if (!stmt) return -1;
    int64_t status = -1;
    if (stmt->command != CMD_SELECT) {
        fail("step requires a SELECT statement");
    } else if (wait_for_lease(stmt->db) && cursor_current(stmt) &&
               (stmt->result.started || execute_locked(stmt) >= 0)) {
        Rows* rows = &stmt->result;
        rows->on_row = rows->next < rows->height;
        status = rows->on_row;
        if (rows->on_row) ++rows->next;
    }
    unlock_stmt(stmt);
    return status;
}

static Value column_value(Stmt* stmt, int64_t col) {
    Rows* rows = &stmt->result;
    if (!wait_for_lease(stmt->db) || !cursor_current(stmt)) return (Value){0};
    if (!rows->on_row || col < 0 || (uint64_t)col >= rows->width) {
        fail("column is out of range or no row is ready");
        return (Value){0};
    }
    return rows->cells[(rows->next - 1) * rows->width + (size_t)col];
}

int64_t keel_sql_stmt_col_i64(int64_t id, int64_t col) {
    Stmt* stmt = lock_stmt(id);
    if (!stmt) return 0;
    Value value = column_value(stmt, col);
    int64_t result = 0;
    if (value.type == VALUE_INT || value.type == VALUE_BOOL) result = value.as.integer;
    else if (!last_error) fail("column is not an INT or BOOL value");
    unlock_stmt(stmt);
    return result;
}

const char* keel_sql_stmt_col_text(int64_t id, int64_t col) {
    Stmt* stmt = lock_stmt(id);
    if (!stmt) return "";
    Value value = column_value(stmt, col);
    const char* result = "";
    if (value.type == VALUE_TEXT) result = value.as.text->bytes;
    else if (!last_error) fail("column is not a TEXT value");
    unlock_stmt(stmt);
    return result;
}

void keel_sql_stmt_finalize(int64_t id) {
    last_error = NULL;
    Handle* stmt = find_handle(id, STMT_HANDLE, true);
    if (stmt) release_handle(stmt);
}

const char* keel_sql_last_error(int64_t db) {
    (void)db;
    return last_error ? last_error : "";
}
