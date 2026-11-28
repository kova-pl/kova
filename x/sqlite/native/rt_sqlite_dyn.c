#include "keel/runtime/rt_sqlite_dyn.h"

#if defined(__wasm__)
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"

#define STUB0(type, name, value) \
    KEEL_WASM_ABI type keel_sqlite_##name(void) { return value; }
#define STUB1(type, name, a, value) \
    KEEL_WASM_ABI type keel_sqlite_##name(int64_t a) { (void)a; return value; }
#define STUB2(type, name, a, b, value) \
    KEEL_WASM_ABI type keel_sqlite_##name(int64_t a, int64_t b) { (void)a; (void)b; return value; }
#define BIND_STUB(name, type) \
    KEEL_WASM_ABI int32_t keel_sqlite_bind_##name(int64_t stmt, int64_t index, type value) { \
        (void)stmt; (void)index; (void)value; return KEEL_SQLITE_UNAVAILABLE; \
    }

#define COLUMN_STUB(name) \
    KEEL_WASM_ABI int32_t keel_sqlite_column_##name##_into(int64_t stmt, int64_t col, int64_t buffer) { \
        (void)stmt; (void)col; (void)buffer; return -1; \
    }

STUB0(int32_t, backend_status, KEEL_SQLITE_UNAVAILABLE)
KEEL_WASM_ABI int64_t keel_sqlite_open(const char* path, int32_t flags) {
    (void)path; (void)flags; return 0;
}
STUB1(int32_t, is_open, db, 0)
STUB1(int32_t, stmt_is_open, stmt, 0)
STUB1(int32_t, close, db, KEEL_SQLITE_UNAVAILABLE)
STUB2(int32_t, busy_timeout, db, ms, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, errcode, db, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, extended_errcode, db, KEEL_SQLITE_UNAVAILABLE)
STUB1(const char*, errmsg, db, "SQLite backend unavailable")
STUB1(const char*, error_message, db, "SQLite backend unavailable")
STUB1(int32_t, get_autocommit, db, 0)
STUB1(int64_t, changes, db, 0)
STUB1(int64_t, total_changes, db, 0)
STUB1(int64_t, last_insert_rowid, db, 0)
KEEL_WASM_ABI int64_t keel_sqlite_prepare(int64_t db, const char* sql) {
    (void)db; (void)sql; return 0;
}
KEEL_WASM_ABI int64_t keel_sqlite_prepare_next(int64_t db, const char* sql, int64_t offset) {
    (void)db; (void)sql; (void)offset; return 0;
}
STUB1(int64_t, next_offset, stmt, 0)
STUB1(int32_t, bind_parameter_count, stmt, 0)
STUB2(int32_t, bind_null, stmt, index, KEEL_SQLITE_UNAVAILABLE)
BIND_STUB(int64, int64_t)
BIND_STUB(double, double)
BIND_STUB(text, const char*)
BIND_STUB(blob, int64_t)
STUB1(int32_t, begin_rows, stmt, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, finish_rows, stmt, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, abort_rows, stmt, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, step, stmt, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, step_rows, stmt, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, reset, stmt, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, clear_bindings, stmt, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, finalize, stmt, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, column_count, stmt, 0)
COLUMN_STUB(name)
STUB2(int32_t, column_type, stmt, col, 0)
STUB2(int64_t, column_int64, stmt, col, 0)
STUB2(double, column_double, stmt, col, 0)
COLUMN_STUB(text)
COLUMN_STUB(blob)
STUB1(const char*, text_view, buffer, "")

#else

#include "keel/runtime/rt_audit_internal.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_types.h"

#include <limits.h>
#include <stdio.h>
#include <string.h>

#if defined(_WIN32)
typedef HMODULE sqlite_module_t;
typedef FARPROC sqlite_symbol_t;
#else
#include <dlfcn.h>
typedef void* sqlite_module_t;
typedef void* sqlite_symbol_t;
#endif

#if defined(_MSC_VER)
#define SQLITE_THREAD_LOCAL __declspec(thread)
#else
#define SQLITE_THREAD_LOCAL _Thread_local
#endif

/* Explicit SQLite 3 ABI. These are SQLite's types, including its default
 * 64-bit integer ABI, independent of the host's typedef for int64_t. */
typedef struct sqlite3 sqlite3;
typedef struct sqlite3_stmt sqlite3_stmt;
typedef long long sqlite3_int64;
typedef unsigned long long sqlite3_uint64;
typedef void (*sqlite_destructor_t)(void*);
#define SQLITE_TRANSIENT ((sqlite_destructor_t)-1)

#define SQLITE_SYMBOLS(X) \
    X(int, sqlite3_open_v2, (const char*, sqlite3**, int, const char*)) \
    X(int, sqlite3_close_v2, (sqlite3*)) \
    X(int, sqlite3_busy_timeout, (sqlite3*, int)) \
    X(int, sqlite3_extended_result_codes, (sqlite3*, int)) \
    X(int, sqlite3_prepare_v2, (sqlite3*, const char*, int, sqlite3_stmt**, const char**)) \
    X(int, sqlite3_exec, (sqlite3*, const char*, int (*)(void*, int, char**, char**), void*, char**)) \
    X(int, sqlite3_stmt_readonly, (sqlite3_stmt*)) \
    X(int, sqlite3_bind_parameter_count, (sqlite3_stmt*)) \
    X(int, sqlite3_bind_null, (sqlite3_stmt*, int)) \
    X(int, sqlite3_bind_int64, (sqlite3_stmt*, int, sqlite3_int64)) \
    X(int, sqlite3_bind_double, (sqlite3_stmt*, int, double)) \
    X(int, sqlite3_bind_text, (sqlite3_stmt*, int, const char*, int, sqlite_destructor_t)) \
    X(int, sqlite3_bind_blob64, (sqlite3_stmt*, int, const void*, sqlite3_uint64, sqlite_destructor_t)) \
    X(int, sqlite3_step, (sqlite3_stmt*)) \
    X(int, sqlite3_reset, (sqlite3_stmt*)) \
    X(int, sqlite3_clear_bindings, (sqlite3_stmt*)) \
    X(int, sqlite3_finalize, (sqlite3_stmt*)) \
    X(int, sqlite3_column_count, (sqlite3_stmt*)) \
    X(const char*, sqlite3_column_name, (sqlite3_stmt*, int)) \
    X(int, sqlite3_column_type, (sqlite3_stmt*, int)) \
    X(sqlite3_int64, sqlite3_column_int64, (sqlite3_stmt*, int)) \
    X(double, sqlite3_column_double, (sqlite3_stmt*, int)) \
    X(int, sqlite3_column_bytes, (sqlite3_stmt*, int)) \
    X(const void*, sqlite3_column_blob, (sqlite3_stmt*, int)) \
    X(const unsigned char*, sqlite3_column_text, (sqlite3_stmt*, int)) \
    X(int, sqlite3_changes, (sqlite3*)) \
    X(int, sqlite3_total_changes, (sqlite3*)) \
    X(sqlite3_int64, sqlite3_last_insert_rowid, (sqlite3*)) \
    X(int, sqlite3_errcode, (sqlite3*)) \
    X(int, sqlite3_extended_errcode, (sqlite3*)) \
    X(const char*, sqlite3_errmsg, (sqlite3*)) \
    X(const char*, sqlite3_errstr, (int)) \
    X(int, sqlite3_get_autocommit, (sqlite3*))

static struct {
#define DECLARE(result, name, args) result (*name) args;
    SQLITE_SYMBOLS(DECLARE)
#undef DECLARE
    sqlite3_int64 (*sqlite3_changes64)(sqlite3*);
    sqlite3_int64 (*sqlite3_total_changes64)(sqlite3*);
    bool loaded;
} sqlite;

static sqlite_module_t sqlite_open_module(const char* path) {
#if defined(_WIN32)
    return LoadLibraryA(path);
#else
    return dlopen(path, RTLD_NOW | RTLD_LOCAL);
#endif
}

static sqlite_symbol_t sqlite_symbol(sqlite_module_t module, const char* name) {
#if defined(_WIN32)
    return GetProcAddress(module, name);
#else
    return dlsym(module, name);
#endif
}

static bool sqlite_load(const char* path) {
    sqlite_module_t module = sqlite_open_module(path);
    if (!module) return false;

#define LOAD(name, required) do { \
    sqlite_symbol_t symbol = sqlite_symbol(module, #name); \
    if (!symbol && (required)) goto fail; \
    _Static_assert(sizeof(sqlite.name) == sizeof(symbol), "dynamic symbol ABI"); \
    memcpy(&sqlite.name, &symbol, sizeof(symbol)); \
} while (0);
#define LOAD_REQUIRED(result, name, args) LOAD(name, true)
    SQLITE_SYMBOLS(LOAD_REQUIRED)
#undef LOAD_REQUIRED
    LOAD(sqlite3_changes64, false)
    LOAD(sqlite3_total_changes64, false)
#undef LOAD

    sqlite.loaded = true;
    return true;
fail:
    memset(&sqlite, 0, sizeof(sqlite));
#if defined(_WIN32)
    FreeLibrary(module);
#else
    dlclose(module);
#endif
    return false;
}

static void sqlite_initialize(void) {
#if defined(_WIN32)
    char path[MAX_PATH];
    DWORD length = GetModuleFileNameA(NULL, path, sizeof(path));
    if (length && length < sizeof(path)) {
        char* end = strrchr(path, '\\');
        if (end && sizeof(path) - (size_t)(end + 1 - path) >= sizeof("sqlite3.dll")) {
            memcpy(end + 1, "sqlite3.dll", sizeof("sqlite3.dll"));
            if (sqlite_load(path)) return;
        }
    }
    length = GetSystemDirectoryA(path, sizeof(path));
    if (length && length <= sizeof(path) - sizeof("\\sqlite3.dll")) {
        memcpy(path + length, "\\sqlite3.dll", sizeof("\\sqlite3.dll"));
        sqlite_load(path);
    }
#elif defined(__APPLE__)
    sqlite_load("/usr/lib/libsqlite3.dylib");
#else
    if (!sqlite_load("libsqlite3.so.0")) sqlite_load("libsqlite3.so");
#endif
}

#if defined(_WIN32)
static INIT_ONCE sqlite_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK sqlite_init_once(PINIT_ONCE once, PVOID arg, PVOID* ctx) {
    (void)once; (void)arg; (void)ctx;
    sqlite_initialize();
    return TRUE;
}
#else
static pthread_once_t sqlite_once = PTHREAD_ONCE_INIT;
#endif

int32_t keel_sqlite_backend_status(void) {
#if defined(_WIN32)
    if (!InitOnceExecuteOnce(&sqlite_once, sqlite_init_once, NULL, NULL)) return KEEL_SQLITE_UNAVAILABLE;
#else
    if (pthread_once(&sqlite_once, sqlite_initialize) != 0) return KEEL_SQLITE_UNAVAILABLE;
#endif
    return sqlite.loaded ? KEEL_SQLITE_OK : KEEL_SQLITE_UNAVAILABLE;
}

typedef struct sqlite_statement sqlite_statement_t;

#if defined(_WIN32)
typedef SRWLOCK sqlite_mutex_t;
#define SQLITE_MUTEX_INITIALIZER SRWLOCK_INIT
static bool mutex_init(sqlite_mutex_t* mutex) { InitializeSRWLock(mutex); return true; }
static void mutex_destroy(sqlite_mutex_t* mutex) { (void)mutex; }
static void mutex_lock(sqlite_mutex_t* mutex) { AcquireSRWLockExclusive(mutex); }
static void mutex_unlock(sqlite_mutex_t* mutex) { ReleaseSRWLockExclusive(mutex); }
#else
typedef pthread_mutex_t sqlite_mutex_t;
#define SQLITE_MUTEX_INITIALIZER PTHREAD_MUTEX_INITIALIZER
static bool mutex_init(sqlite_mutex_t* mutex) { return pthread_mutex_init(mutex, NULL) == 0; }
static void mutex_destroy(sqlite_mutex_t* mutex) { pthread_mutex_destroy(mutex); }
static void mutex_lock(sqlite_mutex_t* mutex) { pthread_mutex_lock(mutex); }
static void mutex_unlock(sqlite_mutex_t* mutex) { pthread_mutex_unlock(mutex); }
#endif

typedef struct {
    sqlite3* native;
    sqlite_statement_t* first;
    sqlite_mutex_t mutex;
    size_t refs;  /* Registry ownership and in-flight callers. */
    int64_t row_writer;  /* Statement owning the result collection savepoint. */
    int status;
    const char* local_error;
} sqlite_db_t;

struct sqlite_statement {
    sqlite3_stmt* native;
    sqlite_db_t* db;
    sqlite_statement_t* next;
    sqlite_statement_t** prev_link;
    int64_t handle;
    int64_t next_offset;
    bool on_row;
    bool done;
    bool dml;
};

static SQLITE_THREAD_LOCAL int open_status;
static SQLITE_THREAD_LOCAL char open_message[512];
static SQLITE_THREAD_LOCAL char connection_message[1024];

typedef struct {
    int64_t handle;
    sqlite_db_t* db;
    sqlite_statement_t* stmt;
    uint32_t next_free;
} sqlite_slot_t;

enum { SLOT_BITS = 24, SLOT_LIMIT = 1u << SLOT_BITS };
#define NO_SLOT UINT32_MAX

static sqlite_mutex_t registry_mutex = SQLITE_MUTEX_INITIALIZER;
static sqlite_slot_t* slots;
static uint32_t slot_capacity;
static uint32_t active_slots;
static uint32_t free_slot = NO_SLOT;
/* Preserve generations across table disposal and refuse allocation at exhaustion. */
static uint64_t generation;

static sqlite_slot_t* find_slot(int64_t handle, bool statement) {
    uint32_t index = (uint64_t)handle & (SLOT_LIMIT - 1);
    if (handle <= 0 || index >= slot_capacity) return NULL;
    sqlite_slot_t* slot = &slots[index];
    return slot->handle == handle && (slot->stmt != NULL) == statement ? slot : NULL;
}

static bool grow_slots(void) {
    if (slot_capacity == SLOT_LIMIT) return false;
    uint32_t capacity = slot_capacity ? slot_capacity * 2 : 8;
    sqlite_slot_t* grown = keel_rt_audit_realloc(slots, slot_capacity * sizeof(*slots),
                                               capacity * sizeof(*slots));
    if (!grown) return false;
    for (uint32_t i = slot_capacity; i < capacity; ++i) {
        grown[i] = (sqlite_slot_t){.next_free = i + 1 < capacity ? i + 1 : NO_SLOT};
    }
    slots = grown;
    free_slot = slot_capacity;
    slot_capacity = capacity;
    return true;
}

static int64_t add_slot(sqlite_db_t* db, sqlite_statement_t* stmt) {
    mutex_lock(&registry_mutex);
    int64_t handle = 0;
    if (generation < ((uint64_t)INT64_MAX >> SLOT_BITS) && (free_slot != NO_SLOT || grow_slots())) {
        uint32_t index = free_slot;
        free_slot = slots[index].next_free;
        handle = (int64_t)((++generation << SLOT_BITS) | index);
        slots[index] = (sqlite_slot_t){.handle = handle, .db = db, .stmt = stmt};
        ++active_slots;
        keel_rt_audit_change_handles(1);
    }
    mutex_unlock(&registry_mutex);
    return handle;
}

/* The caller owns the connection mutex and removes each live slot once. */
static void remove_slot(int64_t handle) {
    mutex_lock(&registry_mutex);
    uint32_t index = (uint64_t)handle & (SLOT_LIMIT - 1);
    slots[index] = (sqlite_slot_t){.next_free = free_slot};
    free_slot = index;
    if (--active_slots == 0) {
        keel_rt_audit_free(slots, slot_capacity * sizeof(*slots));
        slots = NULL;
        slot_capacity = 0;
        free_slot = NO_SLOT;
    }
    keel_rt_audit_change_handles(-1);
    mutex_unlock(&registry_mutex);
}

static void release_db(sqlite_db_t* db) {
    mutex_lock(&registry_mutex);
    bool last = --db->refs == 0;
    mutex_unlock(&registry_mutex);
    if (last) {
        mutex_destroy(&db->mutex);
        keel_rt_audit_free(db, sizeof(*db));
    }
}

/* Pin the connection before waiting on its mutex. Revalidate the slot after
 * locking so a pending caller never uses a statement finalized while waiting. */
static sqlite_db_t* lock_handle(int64_t handle, bool statement, sqlite_statement_t** stmt) {
    mutex_lock(&registry_mutex);
    sqlite_slot_t* slot = find_slot(handle, statement);
    sqlite_db_t* db = slot ? slot->db : NULL;
    if (db) ++db->refs;
    mutex_unlock(&registry_mutex);
    if (!db) return NULL;

    mutex_lock(&db->mutex);
    mutex_lock(&registry_mutex);
    slot = find_slot(handle, statement);
    bool valid = slot != NULL;
    if (valid && stmt) *stmt = slot->stmt;
    mutex_unlock(&registry_mutex);
    if (valid) return db;
    mutex_unlock(&db->mutex);
    release_db(db);
    return NULL;
}

static void unlock_db(sqlite_db_t* db) {
    mutex_unlock(&db->mutex);
    release_db(db);
}

static int32_t is_open(int64_t handle, bool statement) {
    mutex_lock(&registry_mutex);
    bool found = find_slot(handle, statement) != NULL;
    mutex_unlock(&registry_mutex);
    return found;
}

int32_t keel_sqlite_is_open(int64_t db) { return is_open(db, false); }
int32_t keel_sqlite_stmt_is_open(int64_t stmt) { return is_open(stmt, true); }

#define DB_CALL(type, name, args, closed, expression) \
    type keel_sqlite_##name args { \
        sqlite_db_t* db = lock_handle(handle, false, NULL); \
        if (!db) return closed; \
        type result = (expression); \
        unlock_db(db); \
        return result; \
    }

#define STMT_CALL(type, name, args, closed, expression) \
    type keel_sqlite_##name args { \
        sqlite_statement_t* stmt; \
        sqlite_db_t* db = lock_handle(handle, true, &stmt); \
        if (!db) return closed; \
        type result = (expression); \
        unlock_db(db); \
        return result; \
    }

static int record(sqlite_db_t* db, int status, const char* message) {
    db->status = status;
    db->local_error = message;
    return status;
}

static int native_status(sqlite_db_t* db, int status) {
    if (status > KEEL_SQLITE_OK && status < KEEL_SQLITE_ROW &&
        (sqlite.sqlite3_errcode(db->native) & 255) == status) {
        status = sqlite.sqlite3_extended_errcode(db->native);
    }
    return record(db, status, NULL);
}

static int primary_code(int status) { return status < 0 ? status : status & 255; }

static const char* status_message(int status) {
    if (status == KEEL_SQLITE_UNAVAILABLE) return "SQLite backend unavailable";
    if (status == KEEL_SQLITE_CLOSED) return "SQLite handle is closed";
    if (status == KEEL_SQLITE_OK) return "";
    return sqlite.sqlite3_errstr(status);
}

int64_t keel_sqlite_open(const char* path, int32_t flags) {
    open_message[0] = '\0';
    open_status = keel_sqlite_backend_status();
    if (open_status != KEEL_SQLITE_OK) return 0;
    if (!path) {
        open_status = KEEL_SQLITE_MISUSE;
        return 0;
    }

    sqlite_db_t* db = keel_rt_audit_calloc(sizeof(*db));
    if (!db) {
        open_status = KEEL_SQLITE_NOMEM;
        return 0;
    }
    if (!mutex_init(&db->mutex)) {
        open_status = KEEL_SQLITE_NOMEM;
        keel_rt_audit_free(db, sizeof(*db));
        return 0;
    }
    db->refs = 1;
    open_status = sqlite.sqlite3_open_v2(path, &db->native, flags, NULL);
    if (open_status == KEEL_SQLITE_OK) {
        open_status = sqlite.sqlite3_extended_result_codes(db->native, 1);
    }
    if (open_status == KEEL_SQLITE_OK) {
        int64_t handle = add_slot(db, NULL);
        if (handle) return handle;
        open_status = KEEL_SQLITE_NOMEM;
    } else if (db->native) {
        snprintf(open_message, sizeof(open_message), "%s", sqlite.sqlite3_errmsg(db->native));
        int extended = sqlite.sqlite3_extended_errcode(db->native);
        if (extended != KEEL_SQLITE_OK) open_status = extended;
    }
    if (db->native) sqlite.sqlite3_close_v2(db->native);
    release_db(db);
    return 0;
}

static int finalize(sqlite_statement_t* stmt);

static int rollback_rows(sqlite_db_t* db) {
    if (!db->row_writer) return KEEL_SQLITE_OK;
    /* The savepoint started in autocommit, so a full ROLLBACK affects only
     * this write. It also works with a RETURNING cursor still on its row. */
    if (!sqlite.sqlite3_get_autocommit(db->native)) {
        int status = sqlite.sqlite3_exec(db->native, "ROLLBACK", NULL, NULL, NULL);
        if (status != KEEL_SQLITE_OK) return native_status(db, status);
    }
    db->row_writer = 0;
    return KEEL_SQLITE_OK;
}

static int close_db(sqlite_db_t* db, int64_t handle) {
    /* Try rollback before finalizing. If SQLite cannot run ROLLBACK, the
     * explicit transaction still prevents finalize from committing it. */
    rollback_rows(db);
    while (db->first) finalize(db->first);
    int status = sqlite.sqlite3_close_v2(db->native);
    if (status != KEEL_SQLITE_OK) return native_status(db, status);
    remove_slot(handle);
    release_db(db);
    return KEEL_SQLITE_OK;
}

DB_CALL(int32_t, close, (int64_t handle), KEEL_SQLITE_OK, close_db(db, handle))

static int busy_timeout(sqlite_db_t* db, int64_t ms) {
    if (ms < 0 || ms > INT_MAX) return record(db, KEEL_SQLITE_RANGE, "SQLite busy timeout out of range");
    if (ms && !keel_rt_audit_allow_alloc()) return record(db, KEEL_SQLITE_NOMEM, NULL);
    return native_status(db, sqlite.sqlite3_busy_timeout(db->native, (int)ms));
}

DB_CALL(int32_t, busy_timeout, (int64_t handle, int64_t ms), KEEL_SQLITE_CLOSED, busy_timeout(db, ms))

int32_t keel_sqlite_extended_errcode(int64_t handle) {
    if (!handle) return open_status;
    sqlite_db_t* db = lock_handle(handle, false, NULL);
    if (!db) return KEEL_SQLITE_CLOSED;
    int status = db->status;
    unlock_db(db);
    return status;
}

int32_t keel_sqlite_errcode(int64_t handle) {
    return primary_code(keel_sqlite_extended_errcode(handle));
}

const char* keel_sqlite_errmsg(int64_t handle) {
    if (!handle) return open_message[0] ? open_message : status_message(open_status);
    sqlite_db_t* db = lock_handle(handle, false, NULL);
    if (!db) return status_message(KEEL_SQLITE_CLOSED);
    const char* message = db->local_error;
    if (!message && db->status > 0 && db->status != KEEL_SQLITE_ROW && db->status != KEEL_SQLITE_DONE &&
        db->status == sqlite.sqlite3_extended_errcode(db->native)) {
        snprintf(connection_message, sizeof(connection_message), "%s", sqlite.sqlite3_errmsg(db->native));
        message = connection_message;
    }
    if (!message) message = status_message(db->status);
    unlock_db(db);
    return message;
}

const char* keel_sqlite_error_message(int64_t handle) {
    const char* message = keel_sqlite_errmsg(handle);
    if (message != open_message && message != connection_message) return message;
    size_t size = strlen(message) + 1;
    char* copy = keel_mem_scoped_alloc(keel_mem_current(), size, 1);
    if (!copy) return status_message(keel_sqlite_extended_errcode(handle));
    memcpy(copy, message, size);
    return copy;
}

DB_CALL(int32_t, get_autocommit, (int64_t handle), 0, sqlite.sqlite3_get_autocommit(db->native))

/* SQLite before 3.37 provides only the 32-bit change counter, widened here. */
DB_CALL(int64_t, changes, (int64_t handle), 0,
        sqlite.sqlite3_changes64 ? sqlite.sqlite3_changes64(db->native) : sqlite.sqlite3_changes(db->native))

DB_CALL(int64_t, total_changes, (int64_t handle), 0,
        sqlite.sqlite3_total_changes64 ? sqlite.sqlite3_total_changes64(db->native)
                                       : sqlite.sqlite3_total_changes(db->native))

DB_CALL(int64_t, last_insert_rowid, (int64_t handle), 0, sqlite.sqlite3_last_insert_rowid(db->native))

static bool sql_space(char ch) {
    return ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r' || ch == '\f' || ch == '\v';
}

static const char* skip_trivia(const char* sql) {
    for (;;) {
        if (sql_space(*sql)) {
            ++sql;
        } else if (sql[0] == '-' && sql[1] == '-') {
            sql += 2;
            while (*sql && *sql != '\n') ++sql;
        } else if (sql[0] == '/' && sql[1] == '*' && sql[2]) {
            const char* end = strstr(sql + 2, "*/");
            sql = end ? end + 2 : sql + strlen(sql);
        } else if ((unsigned char)sql[0] == 0xef && (unsigned char)sql[1] == 0xbb &&
                   (unsigned char)sql[2] == 0xbf) {
            sql += 3;
        } else {
            return sql;
        }
    }
}

static const char* skip_empty_statements(const char* sql) {
    sql = skip_trivia(sql);
    while (*sql == ';') sql = skip_trivia(sql + 1);
    return sql;
}

static bool identifier_char(unsigned char ch) {
    return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
           (ch >= '0' && ch <= '9') || ch == '_' || ch == '$' || ch >= 0x80;
}

/* Match a complete unquoted SQLite keyword and advance over the following trivia. */
static bool take_keyword(const char** sql, const char* upper) {
    const char* p = *sql;
    for (; *upper; ++upper, ++p) {
        char ch = *p;
        if (ch >= 'a' && ch <= 'z') ch -= 'a' - 'A';
        if (ch != *upper) return false;
    }
    if (identifier_char((unsigned char)*p)) return false;
    *sql = skip_trivia(p);
    return true;
}

static const char* skip_quoted(const char* sql) {
    char delimiter = *sql++;
    if (delimiter == '[') {
        /* SQLite's bracket token ends at the first closing bracket. */
        while (*sql && *sql != ']') ++sql;
        return *sql ? sql + 1 : sql;
    }
    while (*sql) {
        if (*sql++ == delimiter) {
            if (*sql != delimiter) return sql;
            ++sql;
        }
    }
    return sql;
}

static const char* skip_parameter(const char* sql) {
    const char* p = sql + 1;
    bool has_name = false;
    while (*p) {
        if (identifier_char((unsigned char)*p)) {
            has_name = true;
            ++p;
        } else if (p[0] == ':' && p[1] == ':') {
            p += 2;
        } else {
            break;
        }
    }
    /* SQLite accepts a Tcl-style parenthesized suffix on a named parameter. */
    if (has_name && *p == '(') {
        ++p;
        while (*p && *p != ')' && !sql_space(*p)) ++p;
        if (*p == ')') ++p;
    }
    return p;
}

static bool starts_trigger(const char* sql) {
    if (take_keyword(&sql, "EXPLAIN") && take_keyword(&sql, "QUERY") && !take_keyword(&sql, "PLAN")) {
        return false;
    }
    if (!take_keyword(&sql, "CREATE")) return false;
    if (!take_keyword(&sql, "TEMP")) take_keyword(&sql, "TEMPORARY");
    return take_keyword(&sql, "TRIGGER");
}

/* Check boundaries without preparing SQL. Some PRAGMAs take effect at
 * prepare time. A trigger's body is terminated by the token sequence ; END ;. */
static bool single_statement(const char* sql) {
    bool trigger = starts_trigger(sql);
    while (*sql) {
        switch (*sql) {
        case ';': {
            const char* tail = skip_trivia(sql + 1);
            if (!trigger) return !*skip_empty_statements(tail);
            if (take_keyword(&tail, "END") && (!*tail || *tail == ';')) {
                return !*skip_empty_statements(tail);
            }
            ++sql;
            break;
        }
        case '\'': case '"': case '`': case '[':
            sql = skip_quoted(sql);
            break;
        case '$': case ':': case '@': case '#':
            sql = skip_parameter(sql);
            break;
        default:
            if (identifier_char((unsigned char)*sql)) {
                do { ++sql; } while (identifier_char((unsigned char)*sql));
            } else {
                ++sql;
            }
            break;
        }
        sql = skip_trivia(sql);
    }
    return true;
}

static bool starts_dml(const char* sql) {
    /* A WITH statement can also be a SELECT. stmt_readonly filters that out
     * when deciding whether to start the savepoint. */
    return take_keyword(&sql, "INSERT") || take_keyword(&sql, "UPDATE") ||
           take_keyword(&sql, "DELETE") || take_keyword(&sql, "REPLACE") ||
           take_keyword(&sql, "WITH");
}

static int collecting_rows(sqlite_db_t* db) {
    return record(db, KEEL_SQLITE_BUSY, "SQLite is collecting rows from a write");
}

static int64_t prepare(sqlite_db_t* db, const char* sql, int64_t offset, bool single) {
    if (db->row_writer) {
        collecting_rows(db);
        return 0;
    }
    if (!sql || offset < 0 || (uint64_t)offset > strlen(sql)) {
        record(db, KEEL_SQLITE_MISUSE, "invalid SQLite SQL input or offset");
        return 0;
    }
    const char* start = skip_empty_statements(sql + offset);
    if (!*start) {
        record(db, single ? KEEL_SQLITE_ERROR : KEEL_SQLITE_OK, single ? "SQLite statement is empty" : NULL);
        return 0;
    }
    if (single && !single_statement(start)) {
        record(db, KEEL_SQLITE_ERROR, "expected one SQLite statement");
        return 0;
    }
    sqlite_statement_t* stmt = keel_rt_audit_calloc(sizeof(*stmt));
    if (!stmt) {
        record(db, KEEL_SQLITE_NOMEM, NULL);
        return 0;
    }
    const char* tail;
    int status = sqlite.sqlite3_prepare_v2(db->native, start, -1, &stmt->native, &tail);
    native_status(db, status);
    if (status == KEEL_SQLITE_OK && single && (!stmt->native || *skip_empty_statements(tail))) {
        status = record(db, KEEL_SQLITE_ERROR, stmt->native ? "expected one SQLite statement" : "SQLite statement is empty");
    }
    if (status != KEEL_SQLITE_OK || !stmt->native) {
        if (stmt->native) sqlite.sqlite3_finalize(stmt->native);
        keel_rt_audit_free(stmt, sizeof(*stmt));
        return 0;
    }

    stmt->handle = add_slot(db, stmt);
    if (!stmt->handle) {
        sqlite.sqlite3_finalize(stmt->native);
        keel_rt_audit_free(stmt, sizeof(*stmt));
        record(db, KEEL_SQLITE_NOMEM, NULL);
        return 0;
    }
    stmt->db = db;
    stmt->dml = starts_dml(start);
    stmt->next_offset = tail - sql;
    stmt->next = db->first;
    stmt->prev_link = &db->first;
    if (stmt->next) stmt->next->prev_link = &stmt->next;
    db->first = stmt;
    return stmt->handle;
}

DB_CALL(int64_t, prepare, (int64_t handle, const char* sql), 0, prepare(db, sql, 0, true))
DB_CALL(int64_t, prepare_next, (int64_t handle, const char* sql, int64_t offset), 0,
        prepare(db, sql, offset, false))

STMT_CALL(int64_t, next_offset, (int64_t handle), 0, stmt->next_offset)
STMT_CALL(int32_t, bind_parameter_count, (int64_t handle), KEEL_SQLITE_CLOSED,
          sqlite.sqlite3_bind_parameter_count(stmt->native))

static bool valid_index(sqlite_statement_t* stmt, int64_t index) {
    if (index > 0 && index <= INT_MAX) return true;
    record(stmt->db, KEEL_SQLITE_RANGE, NULL);
    return false;
}

STMT_CALL(int32_t, bind_null, (int64_t handle, int64_t index), KEEL_SQLITE_CLOSED,
          valid_index(stmt, index) ? native_status(db, sqlite.sqlite3_bind_null(stmt->native, (int)index))
                                   : KEEL_SQLITE_RANGE)
STMT_CALL(int32_t, bind_int64, (int64_t handle, int64_t index, int64_t value), KEEL_SQLITE_CLOSED,
          valid_index(stmt, index) ? native_status(db, sqlite.sqlite3_bind_int64(stmt->native, (int)index, value))
                                   : KEEL_SQLITE_RANGE)
STMT_CALL(int32_t, bind_double, (int64_t handle, int64_t index, double value), KEEL_SQLITE_CLOSED,
          valid_index(stmt, index) ? native_status(db, sqlite.sqlite3_bind_double(stmt->native, (int)index, value))
                                   : KEEL_SQLITE_RANGE)

static int bind_text(sqlite_statement_t* stmt, int64_t index, const char* text) {
    sqlite_db_t* db = stmt->db;
    if (!valid_index(stmt, index)) return KEEL_SQLITE_RANGE;
    if (!text) return record(db, KEEL_SQLITE_MISUSE, "SQLite text binding is missing");
    if (!keel_rt_audit_allow_alloc()) return record(db, KEEL_SQLITE_NOMEM, NULL);
    return native_status(db, sqlite.sqlite3_bind_text(stmt->native, (int)index, text, -1, SQLITE_TRANSIENT));
}

static int bind_blob(sqlite_statement_t* stmt, int64_t index, int64_t buffer) {
    sqlite_db_t* db = stmt->db;
    if (!valid_index(stmt, index)) return KEEL_SQLITE_RANGE;
    if (!buffer) return record(db, KEEL_SQLITE_MISUSE, "SQLite blob binding is missing");
    if (!keel_rt_audit_allow_alloc()) return record(db, KEEL_SQLITE_NOMEM, NULL);
    int64_t len = keel_bytes_len(buffer);
    const char* data = len ? keel_bytes_data(buffer) : "";
    return native_status(db, sqlite.sqlite3_bind_blob64(stmt->native, (int)index, data,
                                                        (sqlite3_uint64)len, SQLITE_TRANSIENT));
}

STMT_CALL(int32_t, bind_text, (int64_t handle, int64_t index, const char* text), KEEL_SQLITE_CLOSED,
          bind_text(stmt, index, text))
STMT_CALL(int32_t, bind_blob, (int64_t handle, int64_t index, int64_t buffer), KEEL_SQLITE_CLOSED,
          bind_blob(stmt, index, buffer))

static int row_transaction_command(sqlite_db_t* db, const char* sql) {
    if (!keel_rt_audit_allow_alloc()) return record(db, KEEL_SQLITE_NOMEM, NULL);
    return native_status(db, sqlite.sqlite3_exec(db->native, sql, NULL, NULL, NULL));
}

static int begin_rows(sqlite_statement_t* stmt) {
    sqlite_db_t* db = stmt->db;
    if (db->row_writer) return collecting_rows(db);
    if (!stmt->dml || sqlite.sqlite3_stmt_readonly(stmt->native) ||
        sqlite.sqlite3_column_count(stmt->native) == 0 ||
        !sqlite.sqlite3_get_autocommit(db->native)) return KEEL_SQLITE_OK;
    if (stmt->on_row || stmt->done) {
        return record(db, KEEL_SQLITE_MISUSE, "reset the SQLite statement before collecting rows");
    }
    int status = row_transaction_command(db, "SAVEPOINT keel_sqlite_returning");
    if (status == KEEL_SQLITE_OK) db->row_writer = stmt->handle;
    return status;
}

static int reset_cursor(sqlite_statement_t* stmt) {
    stmt->on_row = false;
    stmt->done = false;
    return sqlite.sqlite3_reset(stmt->native);
}

static int finish_rows(sqlite_statement_t* stmt) {
    sqlite_db_t* db = stmt->db;
    if (db->row_writer != stmt->handle) return KEEL_SQLITE_OK;
    if (!stmt->done) return record(db, KEEL_SQLITE_MISUSE, "SQLite statement has not finished");

    /* Ensure the write cursor has finished before RELEASE tries to commit. */
    int status = native_status(db, reset_cursor(stmt));
    if (status != KEEL_SQLITE_OK) return status;
    status = row_transaction_command(db, "RELEASE keel_sqlite_returning");
    if (status == KEEL_SQLITE_OK) db->row_writer = 0;
    return status;
}

static int abort_rows(sqlite_statement_t* stmt) {
    sqlite_db_t* db = stmt->db;
    return db->row_writer == stmt->handle ? rollback_rows(db) : KEEL_SQLITE_OK;
}

static int discard_rows(sqlite_statement_t* stmt) {
    if (stmt->db->row_writer != stmt->handle) return KEEL_SQLITE_OK;
    int status = abort_rows(stmt);
    if (status == KEEL_SQLITE_OK) {
        /* Reset invalidates the old row even if SQLite repeats its prior error. */
        reset_cursor(stmt);
    }
    return status;
}

STMT_CALL(int32_t, begin_rows, (int64_t handle), KEEL_SQLITE_CLOSED, begin_rows(stmt))
STMT_CALL(int32_t, finish_rows, (int64_t handle), KEEL_SQLITE_CLOSED, finish_rows(stmt))
STMT_CALL(int32_t, abort_rows, (int64_t handle), KEEL_SQLITE_OK, discard_rows(stmt))

static int step(sqlite_statement_t* stmt) {
    sqlite_db_t* db = stmt->db;
    if (db->row_writer && db->row_writer != stmt->handle) return collecting_rows(db);
    stmt->on_row = false;
    stmt->done = false;
    /* SQLite's allocator is process-global. Inject at the bridge boundary
     * before stepping instead of replacing the host application's allocator. */
    if (!keel_rt_audit_allow_alloc()) return record(stmt->db, KEEL_SQLITE_NOMEM, NULL);
    int status = sqlite.sqlite3_step(stmt->native);
    stmt->on_row = status == KEEL_SQLITE_ROW;
    stmt->done = status == KEEL_SQLITE_DONE;
    return native_status(db, status);
}

static int step_rows(sqlite_statement_t* stmt) {
    if (stmt->db->row_writer != stmt->handle) {
        int status = begin_rows(stmt);
        if (status != KEEL_SQLITE_OK) return status;
    }
    int status = step(stmt);
    if (status == KEEL_SQLITE_DONE) {
        int finish = finish_rows(stmt);
        if (finish != KEEL_SQLITE_OK) return finish;
    }
    return status;
}

static int reset(sqlite_statement_t* stmt) {
    int status = abort_rows(stmt);
    if (status != KEEL_SQLITE_OK) return status;
    return native_status(stmt->db, reset_cursor(stmt));
}

static int finalize(sqlite_statement_t* stmt) {
    sqlite_db_t* db = stmt->db;
    int rollback = abort_rows(stmt);
    remove_slot(stmt->handle);
    *stmt->prev_link = stmt->next;
    if (stmt->next) stmt->next->prev_link = stmt->prev_link;
    int status = sqlite.sqlite3_finalize(stmt->native);
    keel_rt_audit_free(stmt, sizeof(*stmt));
    return rollback == KEEL_SQLITE_OK ? native_status(db, status) : record(db, rollback, NULL);
}

STMT_CALL(int32_t, step, (int64_t handle), KEEL_SQLITE_CLOSED, step(stmt))
STMT_CALL(int32_t, step_rows, (int64_t handle), KEEL_SQLITE_CLOSED, step_rows(stmt))
STMT_CALL(int32_t, reset, (int64_t handle), KEEL_SQLITE_CLOSED, reset(stmt))
STMT_CALL(int32_t, clear_bindings, (int64_t handle), KEEL_SQLITE_CLOSED,
          native_status(db, sqlite.sqlite3_clear_bindings(stmt->native)))
STMT_CALL(int32_t, finalize, (int64_t handle), KEEL_SQLITE_OK, finalize(stmt))
STMT_CALL(int32_t, column_count, (int64_t handle), KEEL_SQLITE_CLOSED,
          sqlite.sqlite3_column_count(stmt->native))

static bool column_valid(sqlite_statement_t* stmt, int64_t col, bool needs_row) {
    if (col < 0 || col >= sqlite.sqlite3_column_count(stmt->native)) {
        record(stmt->db, KEEL_SQLITE_RANGE, "SQLite column index out of range");
        return false;
    }
    if (needs_row && !stmt->on_row) {
        record(stmt->db, KEEL_SQLITE_MISUSE, "SQLite statement has no current row");
        return false;
    }
    return true;
}

static int32_t copy_column(sqlite_db_t* db, const void* data, size_t size, bool text, int64_t buffer) {
    if (!buffer || keel_bytes_is_arena_backed(buffer)) {
        record(db, KEEL_SQLITE_MISUSE, "SQLite column copy requires owned Bytes");
        return -1;
    }
    if (text && (memchr(data, 0, size) || !keel_utf8_validate(data, size))) {
        record(db, KEEL_SQLITE_MISMATCH, "SQLite text is not a Keel String");
        return -1;
    }
    int64_t length = (int64_t)size + text;
    if (length > keel_bytes_capacity(buffer) && !keel_bytes_reserve(buffer, length - keel_bytes_len(buffer))) {
        record(db, KEEL_SQLITE_NOMEM, NULL);
        return -1;
    }
    char* destination = keel_bytes_data(buffer);
    if (size) memcpy(destination, data, size);
    if (text) destination[size] = '\0';
    keel_bytes_commit(buffer, length);
    return 0;
}

static int32_t column_name_into(sqlite_statement_t* stmt, int64_t col, int64_t buffer) {
    if (!column_valid(stmt, col, false)) return -1;
    const char* name = sqlite.sqlite3_column_name(stmt->native, (int)col);
    if (name) return copy_column(stmt->db, name, strlen(name), true, buffer);
    record(stmt->db, KEEL_SQLITE_NOMEM, NULL);
    return -1;
}

STMT_CALL(int32_t, column_type, (int64_t handle, int64_t col), KEEL_SQLITE_CLOSED,
          column_valid(stmt, col, true) ? sqlite.sqlite3_column_type(stmt->native, (int)col) : 0)
STMT_CALL(int64_t, column_int64, (int64_t handle, int64_t col), 0,
          column_valid(stmt, col, true) ? sqlite.sqlite3_column_int64(stmt->native, (int)col) : 0)
STMT_CALL(double, column_double, (int64_t handle, int64_t col), 0,
          column_valid(stmt, col, true) ? sqlite.sqlite3_column_double(stmt->native, (int)col) : 0)

static int32_t column_text_into(sqlite_statement_t* stmt, int64_t col, int64_t buffer) {
    if (!column_valid(stmt, col, true)) return -1;
    const unsigned char* data = sqlite.sqlite3_column_text(stmt->native, (int)col);
    if (!data) {
        int status = primary_code(sqlite.sqlite3_errcode(stmt->db->native));
        record(stmt->db, status == KEEL_SQLITE_NOMEM ? status : KEEL_SQLITE_MISMATCH, NULL);
        return -1;
    }
    return copy_column(stmt->db, data, (size_t)sqlite.sqlite3_column_bytes(stmt->native, (int)col), true, buffer);
}

static int32_t column_blob_into(sqlite_statement_t* stmt, int64_t col, int64_t buffer) {
    if (!column_valid(stmt, col, true)) return -1;
    const void* data = sqlite.sqlite3_column_blob(stmt->native, (int)col);
    int size = sqlite.sqlite3_column_bytes(stmt->native, (int)col);
    if (!data && primary_code(sqlite.sqlite3_errcode(stmt->db->native)) == KEEL_SQLITE_NOMEM) {
        record(stmt->db, KEEL_SQLITE_NOMEM, NULL);
        return -1;
    }
    return copy_column(stmt->db, data, (size_t)size, false, buffer);
}

STMT_CALL(int32_t, column_name_into, (int64_t handle, int64_t col, int64_t buffer), -1,
          column_name_into(stmt, col, buffer))
STMT_CALL(int32_t, column_text_into, (int64_t handle, int64_t col, int64_t buffer), -1,
          column_text_into(stmt, col, buffer))
STMT_CALL(int32_t, column_blob_into, (int64_t handle, int64_t col, int64_t buffer), -1,
          column_blob_into(stmt, col, buffer))

const char* keel_sqlite_text_view(int64_t buffer) { return buffer ? keel_bytes_data(buffer) : ""; }

#endif
