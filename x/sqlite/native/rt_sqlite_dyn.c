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
KEEL_WASM_ABI const char* keel_sqlite_status_message(int32_t status) {
    (void)status; return "SQLite backend unavailable";
}
STUB1(int32_t, get_autocommit, db, 0)
STUB1(int32_t, reset_session, db, KEEL_SQLITE_UNAVAILABLE)
STUB1(int32_t, interrupt, db, KEEL_SQLITE_UNAVAILABLE)
KEEL_WASM_ABI int32_t keel_sqlite_wal_checkpoint(int64_t db, int32_t mode, keel_sqlite_checkpoint_frames_t* frames) {
    (void)db; (void)mode;
    if (frames) *frames = (keel_sqlite_checkpoint_frames_t){-1, -1};
    return KEEL_SQLITE_UNAVAILABLE;
}
KEEL_WASM_ABI int32_t keel_sqlite_backup_to(int64_t db, const char* dest_path) {
    (void)db; (void)dest_path; return KEEL_SQLITE_UNAVAILABLE;
}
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
KEEL_WASM_ABI int32_t keel_sqlite_bind_parameter_index(int64_t stmt, const char* name) {
    (void)stmt; (void)name; return 0;
}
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
KEEL_WASM_ABI int64_t keel_sqlite_blob_open(int64_t db, const char* db_name, const char* table,
                                           const char* column, int64_t rowid, int32_t read_write) {
    (void)db; (void)db_name; (void)table; (void)column; (void)rowid; (void)read_write; return 0;
}
STUB1(int32_t, blob_is_open, blob, 0)
STUB1(int64_t, blob_bytes, blob, KEEL_SQLITE_UNAVAILABLE)
KEEL_WASM_ABI int32_t keel_sqlite_blob_read(int64_t blob, int64_t offset, int64_t size, int64_t buffer) {
    (void)blob; (void)offset; (void)size; (void)buffer; return KEEL_SQLITE_UNAVAILABLE;
}
KEEL_WASM_ABI int32_t keel_sqlite_blob_write(int64_t blob, int64_t offset, int64_t buffer) {
    (void)blob; (void)offset; (void)buffer; return KEEL_SQLITE_UNAVAILABLE;
}
STUB1(int32_t, blob_close, blob, KEEL_SQLITE_UNAVAILABLE)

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
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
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
typedef struct sqlite3_backup sqlite3_backup;
typedef struct sqlite3_blob sqlite3_blob;
typedef long long sqlite3_int64;
typedef unsigned long long sqlite3_uint64;
typedef void (*sqlite_destructor_t)(void*);
#define SQLITE_TRANSIENT ((sqlite_destructor_t)-1)

#define SQLITE_REQUIRED_SYMBOLS(X) \
    X(int, sqlite3_threadsafe, (void)) \
    X(int, sqlite3_open_v2, (const char*, sqlite3**, int, const char*)) \
    X(int, sqlite3_close_v2, (sqlite3*)) \
    X(int, sqlite3_busy_timeout, (sqlite3*, int)) \
    X(int, sqlite3_extended_result_codes, (sqlite3*, int)) \
    X(int, sqlite3_prepare_v2, (sqlite3*, const char*, int, sqlite3_stmt**, const char**)) \
    X(int, sqlite3_exec, (sqlite3*, const char*, int (*)(void*, int, char**, char**), void*, char**)) \
    X(int, sqlite3_stmt_readonly, (sqlite3_stmt*)) \
    X(int, sqlite3_bind_parameter_count, (sqlite3_stmt*)) \
    X(int, sqlite3_bind_parameter_index, (sqlite3_stmt*, const char*)) \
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
    X(void, sqlite3_interrupt, (sqlite3*)) \
    X(const char*, sqlite3_errmsg, (sqlite3*)) \
    X(const char*, sqlite3_errstr, (int)) \
    X(int, sqlite3_get_autocommit, (sqlite3*))

#define SQLITE_OPTIONAL_SYMBOLS(X) \
    X(const char*, sqlite3_db_filename, (sqlite3*, const char*)) \
    X(void, sqlite3_randomness, (int, void*)) \
    X(int, sqlite3_wal_checkpoint_v2, (sqlite3*, const char*, int, int*, int*)) \
    X(sqlite3_backup*, sqlite3_backup_init, (sqlite3*, const char*, sqlite3*, const char*)) \
    X(int, sqlite3_backup_step, (sqlite3_backup*, int)) \
    X(int, sqlite3_backup_finish, (sqlite3_backup*)) \
    X(int, sqlite3_blob_open, (sqlite3*, const char*, const char*, const char*, sqlite3_int64, int, sqlite3_blob**)) \
    X(int, sqlite3_blob_bytes, (sqlite3_blob*)) \
    X(int, sqlite3_blob_read, (sqlite3_blob*, void*, int, int)) \
    X(int, sqlite3_blob_write, (sqlite3_blob*, const void*, int, int)) \
    X(int, sqlite3_blob_close, (sqlite3_blob*)) \
    X(sqlite3_int64, sqlite3_changes64, (sqlite3*)) \
    X(sqlite3_int64, sqlite3_total_changes64, (sqlite3*))

static struct {
#define DECLARE(result, name, args) result (*name) args;
    SQLITE_REQUIRED_SYMBOLS(DECLARE)
    SQLITE_OPTIONAL_SYMBOLS(DECLARE)
#undef DECLARE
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
    SQLITE_REQUIRED_SYMBOLS(LOAD_REQUIRED)
#undef LOAD_REQUIRED
#define LOAD_OPTIONAL(result, name, args) LOAD(name, false)
    SQLITE_OPTIONAL_SYMBOLS(LOAD_OPTIONAL)
#undef LOAD_OPTIONAL
#undef LOAD

    if (!sqlite.sqlite3_threadsafe()) goto fail;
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
typedef struct sqlite_blob sqlite_blob_t;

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
    sqlite_blob_t* first_blob;
    sqlite_mutex_t mutex;
    size_t refs;  /* Registry ownership and in-flight callers. */
    bool closing; /* Read and written under registry_mutex. */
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

struct sqlite_blob {
    sqlite3_blob* native;
    sqlite_blob_t* next;
    sqlite_blob_t** prev_link;
    int64_t handle;
};

static SQLITE_THREAD_LOCAL int open_status;
static SQLITE_THREAD_LOCAL char open_message[512];
static SQLITE_THREAD_LOCAL char connection_message[1024];

typedef enum { DB_SLOT, STMT_SLOT, BLOB_SLOT } sqlite_slot_kind_t;

typedef struct {
    int64_t handle;
    sqlite_db_t* db;
    void* child;
    sqlite_slot_kind_t kind;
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

static sqlite_slot_t* find_slot(int64_t handle, sqlite_slot_kind_t kind) {
    uint32_t index = (uint64_t)handle & (SLOT_LIMIT - 1);
    if (handle <= 0 || index >= slot_capacity) return NULL;
    sqlite_slot_t* slot = &slots[index];
    return slot->handle == handle && slot->kind == kind ? slot : NULL;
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

static int64_t add_slot(sqlite_db_t* db, sqlite_slot_kind_t kind, void* child) {
    mutex_lock(&registry_mutex);
    int64_t handle = 0;
    if (generation < ((uint64_t)INT64_MAX >> SLOT_BITS) && (free_slot != NO_SLOT || grow_slots())) {
        uint32_t index = free_slot;
        free_slot = slots[index].next_free;
        handle = (int64_t)((++generation << SLOT_BITS) | index);
        slots[index] = (sqlite_slot_t){.handle = handle, .db = db, .child = child, .kind = kind};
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
static sqlite_db_t* lock_handle(int64_t handle, sqlite_slot_kind_t kind, void** child) {
    mutex_lock(&registry_mutex);
    sqlite_slot_t* slot = find_slot(handle, kind);
    sqlite_db_t* db = slot ? slot->db : NULL;
    if (db) ++db->refs;
    mutex_unlock(&registry_mutex);
    if (!db) return NULL;

    mutex_lock(&db->mutex);
    mutex_lock(&registry_mutex);
    slot = find_slot(handle, kind);
    bool valid = slot != NULL;
    if (valid && child) *child = slot->child;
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

static int32_t is_open(int64_t handle, sqlite_slot_kind_t kind) {
    mutex_lock(&registry_mutex);
    bool found = find_slot(handle, kind) != NULL;
    mutex_unlock(&registry_mutex);
    return found;
}

int32_t keel_sqlite_is_open(int64_t db) { return is_open(db, DB_SLOT); }
int32_t keel_sqlite_stmt_is_open(int64_t stmt) { return is_open(stmt, STMT_SLOT); }
int32_t keel_sqlite_blob_is_open(int64_t blob) { return is_open(blob, BLOB_SLOT); }

int32_t keel_sqlite_interrupt(int64_t handle) {
    /* step holds the connection mutex. Only the registry guards this call,
     * so it can interrupt step while close still excludes native teardown. */
    mutex_lock(&registry_mutex);
    sqlite_slot_t* slot = find_slot(handle, DB_SLOT);
    bool live = slot && !slot->db->closing;
    if (live) sqlite.sqlite3_interrupt(slot->db->native);
    mutex_unlock(&registry_mutex);
    return live ? KEEL_SQLITE_OK : KEEL_SQLITE_CLOSED;
}

#define DB_CALL(type, name, args, closed, expression) \
    type keel_sqlite_##name args { \
        sqlite_db_t* db = lock_handle(handle, DB_SLOT, NULL); \
        if (!db) return closed; \
        type result = (expression); \
        unlock_db(db); \
        return result; \
    }

#define CHILD_CALL(kind, child_type, child, type, name, args, closed, expression) \
    type keel_sqlite_##name args { \
        void* object; \
        sqlite_db_t* db = lock_handle(handle, kind, &object); \
        if (!db) return closed; \
        child_type* child = object; \
        type result = (expression); \
        unlock_db(db); \
        return result; \
    }

#define STMT_CALL(type, name, args, closed, expression) \
    CHILD_CALL(STMT_SLOT, sqlite_statement_t, stmt, type, name, args, closed, expression)
#define BLOB_CALL(type, name, args, closed, expression) \
    CHILD_CALL(BLOB_SLOT, sqlite_blob_t, blob, type, blob_##name, args, closed, expression)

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

const char* keel_sqlite_status_message(int32_t status) {
    if (status > 0 && keel_sqlite_backend_status() != KEEL_SQLITE_OK) {
        return "SQLite backend unavailable";
    }
    return status_message(status);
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
    enum { SQLITE_OPEN_FULLMUTEX = 0x00010000 };
    open_status = sqlite.sqlite3_open_v2(path, &db->native, flags | SQLITE_OPEN_FULLMUTEX, NULL);
    if (open_status == KEEL_SQLITE_OK) {
        open_status = sqlite.sqlite3_extended_result_codes(db->native, 1);
    }
    if (open_status == KEEL_SQLITE_OK) {
        int64_t handle = add_slot(db, DB_SLOT, NULL);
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

static int close_blob(sqlite_db_t* db, sqlite_blob_t* blob) {
    remove_slot(blob->handle);
    *blob->prev_link = blob->next;
    if (blob->next) blob->next->prev_link = blob->prev_link;
    int status = sqlite.sqlite3_blob_close(blob->native);
    keel_rt_audit_free(blob, sizeof(*blob));
    return native_status(db, status);
}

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
    mutex_lock(&registry_mutex);
    db->closing = true;
    mutex_unlock(&registry_mutex);
    /* Try rollback before finalizing. If SQLite cannot run ROLLBACK, the
     * explicit transaction still prevents finalize from committing it. */
    int first_error = rollback_rows(db);
    while (db->first) {
        int status = finalize(db->first);
        if (first_error == KEEL_SQLITE_OK) first_error = status;
    }
    while (db->first_blob) {
        int status = close_blob(db, db->first_blob);
        if (first_error == KEEL_SQLITE_OK) first_error = status;
    }
    int status = sqlite.sqlite3_close_v2(db->native);
    if (status != KEEL_SQLITE_OK) {
        mutex_lock(&registry_mutex);
        db->closing = false;
        mutex_unlock(&registry_mutex);
        if (first_error == KEEL_SQLITE_OK) return native_status(db, status);
        return record(db, first_error, NULL);
    }
    remove_slot(handle);
    release_db(db);
    return first_error;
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
    sqlite_db_t* db = lock_handle(handle, DB_SLOT, NULL);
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
    sqlite_db_t* db = lock_handle(handle, DB_SLOT, NULL);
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

#define BACKUP_TEMP_SUFFIX ".keel-tmp-XXXXXXXXXXXXXXXX"
#define BACKUP_SIDECAR_SIZE sizeof("-journal")

typedef struct {
    char* path;
    size_t path_size;
    size_t paths_size;
    bool created;
#if defined(_WIN32)
    wchar_t* wide_path;
    wchar_t* wide_dest;
    wchar_t* wide_sidecar;
    int wide_sidecar_capacity;
    size_t wide_size;
#endif
} backup_temp_t;

static void randomize_backup_temp_path(backup_temp_t* temp) {
    static const char hex[] = "0123456789abcdef";
    unsigned char random[8];
    sqlite.sqlite3_randomness(sizeof(random), random);
    char* suffix = temp->path + temp->path_size - 1 - 2 * sizeof(random);
    for (size_t i = 0; i < sizeof(random); ++i) {
        suffix[2 * i] = hex[random[i] >> 4];
        suffix[2 * i + 1] = hex[random[i] & 15];
    }
}

#if defined(_WIN32)
static int prepare_backup_paths(backup_temp_t* temp, const char* dest_path) {
    int dest_len = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, dest_path, -1, NULL, 0);
    int temp_len = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, temp->path, -1, NULL, 0);
    if (!dest_len || !temp_len || temp_len > INT_MAX - (int)BACKUP_SIDECAR_SIZE) return KEEL_SQLITE_CANTOPEN;
    temp->wide_sidecar_capacity = temp_len + (int)BACKUP_SIDECAR_SIZE - 1;
    size_t wide_count = (size_t)temp_len + dest_len;
    if (wide_count > SIZE_MAX / sizeof(wchar_t) - temp->wide_sidecar_capacity) return KEEL_SQLITE_NOMEM;
    temp->wide_size = (wide_count + temp->wide_sidecar_capacity) * sizeof(wchar_t);
    temp->wide_path = keel_rt_audit_malloc(temp->wide_size);
    if (!temp->wide_path) return KEEL_SQLITE_NOMEM;
    temp->wide_dest = temp->wide_path + temp_len;
    temp->wide_sidecar = temp->wide_dest + dest_len;
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, dest_path, -1, temp->wide_dest, dest_len)) {
        return KEEL_SQLITE_CANTOPEN;
    }
    return KEEL_SQLITE_OK;
}

static int create_backup_temp(backup_temp_t* temp) {
    int temp_len = (int)(temp->wide_dest - temp->wide_path);
    for (int attempt = 0; attempt < 16; ++attempt) {
        randomize_backup_temp_path(temp);
        if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, temp->path, -1, temp->wide_path, temp_len)) {
            return KEEL_SQLITE_CANTOPEN;
        }
        // NULL security attributes make the handle non-inheritable.
        HANDLE file = CreateFileW(temp->wide_path, GENERIC_WRITE, 0, NULL, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
        if (file != INVALID_HANDLE_VALUE) {
            temp->created = true;
            return CloseHandle(file) ? KEEL_SQLITE_OK : KEEL_SQLITE_CANTOPEN;
        }
        DWORD error = GetLastError();
        if (error != ERROR_FILE_EXISTS && error != ERROR_ALREADY_EXISTS) break;
    }
    return KEEL_SQLITE_CANTOPEN;
}

static bool publish_backup(const backup_temp_t* temp, const char* dest_path) {
    (void)dest_path;
    return MoveFileExW(temp->wide_path, temp->wide_dest, MOVEFILE_REPLACE_EXISTING) != 0;
}
#else
static int create_backup_temp(backup_temp_t* temp) {
    for (int attempt = 0; attempt < 16; ++attempt) {
        randomize_backup_temp_path(temp);
        int file = open(temp->path, O_CREAT | O_EXCL | O_RDWR | O_CLOEXEC, 0600);
        if (file >= 0) {
            temp->created = true;
            return close(file) == 0 ? KEEL_SQLITE_OK : KEEL_SQLITE_CANTOPEN;
        }
        if (errno != EEXIST) break;
    }
    return KEEL_SQLITE_CANTOPEN;
}

static bool publish_backup(const backup_temp_t* temp, const char* dest_path) {
    return rename(temp->path, dest_path) == 0;
}
#endif

/* Only pass remove=true for the private file, after its SQLite handle closes. */
static int backup_sidecars(const backup_temp_t* temp, const char* path, bool remove) {
    static const char suffixes[][BACKUP_SIDECAR_SIZE] = {"-journal", "-wal", "-shm"};
    char* sidecar = temp->path + temp->path_size;
    size_t len = strlen(path);
    memcpy(sidecar, path, len);
    int status = KEEL_SQLITE_OK;
    for (size_t i = 0; i < sizeof(suffixes) / sizeof(suffixes[0]); ++i) {
        memcpy(sidecar + len, suffixes[i], sizeof(suffixes[i]));
#if defined(_WIN32)
        if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, sidecar, -1,
                                 temp->wide_sidecar, temp->wide_sidecar_capacity)) {
            return KEEL_SQLITE_IOERR;
        }
        bool found = remove ? DeleteFileW(temp->wide_sidecar) != 0
                            : GetFileAttributesW(temp->wide_sidecar) != INVALID_FILE_ATTRIBUTES;
        bool missing = !found && GetLastError() == ERROR_FILE_NOT_FOUND;
#else
        struct stat info;
        bool found = (remove ? unlink(sidecar) : lstat(sidecar, &info)) == 0;
        bool missing = !found && errno == ENOENT;
#endif
        if (found && !remove) return KEEL_SQLITE_BUSY;
        if (!found && !missing) {
            if (!remove) return KEEL_SQLITE_IOERR;
            status = KEEL_SQLITE_IOERR;
        }
    }
    return status;
}

static int check_backup_sidecars(sqlite_db_t* db, const backup_temp_t* temp, const char* path) {
    int status = backup_sidecars(temp, path, false);
    if (status == KEEL_SQLITE_BUSY) {
        return record(db, status, "SQLite backup destination has recovery sidecar files");
    }
    if (status != KEEL_SQLITE_OK) {
        return record(db, status, "could not check SQLite backup destination recovery sidecar files");
    }
    return status;
}

static void cleanup_backup_temp(const backup_temp_t* temp) {
#if defined(_WIN32)
    if (temp->created) DeleteFileW(temp->wide_path);
    keel_rt_audit_free(temp->wide_path, temp->wide_size);
#else
    if (temp->created) unlink(temp->path);
#endif
    keel_rt_audit_free(temp->path, temp->paths_size);
}

static bool backup_files_match(const char* source, const char* dest) {
    if (!source || !*source) return false;
    if (strcmp(source, dest) == 0) return true;
#if !defined(_WIN32)
    struct stat source_stat, dest_stat;
    return stat(source, &source_stat) == 0 && stat(dest, &dest_stat) == 0 &&
           source_stat.st_dev == dest_stat.st_dev && source_stat.st_ino == dest_stat.st_ino;
#else
    return false;
#endif
}

typedef struct {
    const char* dest;
    bool match;
} backup_match_t;

static int match_backup_main(void* context, int count, char** values, char** columns) {
    (void)columns;
    backup_match_t* match = context;
    if (count >= 3 && values[1] && strcmp(values[1], "main") == 0) {
        match->match = backup_files_match(values[2], match->dest);
    }
    return 0;
}

static int check_backup_destination(sqlite_db_t* db, const char* path) {
    backup_match_t match = {.dest = path};
    if (sqlite.sqlite3_db_filename) {
        match.match = backup_files_match(sqlite.sqlite3_db_filename(db->native, "main"), match.dest);
    } else {
        int status = sqlite.sqlite3_exec(db->native, "PRAGMA database_list", match_backup_main, &match, NULL);
        if (status != KEEL_SQLITE_OK) return native_status(db, status);
    }
    if (match.match) return record(db, KEEL_SQLITE_MISUSE, "SQLite backup destination is the source file");
    return KEEL_SQLITE_OK;
}

static int copy_backup(sqlite_db_t* db, sqlite3* dest) {
    sqlite3_backup* backup = sqlite.sqlite3_backup_init(dest, "main", db->native, "main");
    if (!backup) {
        return record(db, sqlite.sqlite3_extended_errcode(dest), "could not initialize SQLite backup");
    }
    int status;
    do {
        status = keel_rt_audit_allow_alloc() ? sqlite.sqlite3_backup_step(backup, 128) : KEEL_SQLITE_NOMEM;
    } while (status == KEEL_SQLITE_OK);
    /* Closing an incomplete backup rolls back its destination transaction. */
    int finish = sqlite.sqlite3_backup_finish(backup);
    if (status == KEEL_SQLITE_DONE) status = finish;
    return record(db, status, status == KEEL_SQLITE_OK ? NULL : "could not complete SQLite backup");
}

static int backup_journal_mode(void* context, int count, char** values, char** columns) {
    (void)columns;
    bool* standalone = context;
    *standalone = count == 1 && values[0] && strcmp(values[0], "delete") == 0;
    return 0;
}

static int finish_backup_file(sqlite_db_t* db, sqlite3* dest) {
    // The copied database header can specify WAL. Publish a standalone file.
    bool standalone = false;
    int status = sqlite.sqlite3_exec(dest, "PRAGMA locking_mode=EXCLUSIVE; PRAGMA journal_mode=DELETE",
                                    backup_journal_mode, &standalone, NULL);
    if (status == KEEL_SQLITE_OK && !standalone) status = KEEL_SQLITE_IOERR;
    if (status != KEEL_SQLITE_OK) return record(db, status, "could not finalize SQLite backup journal mode");
    return status;
}

static int backup_to(sqlite_db_t* db, const char* path) {
    if (!sqlite.sqlite3_backup_init || !sqlite.sqlite3_backup_step || !sqlite.sqlite3_backup_finish) {
        return record(db, KEEL_SQLITE_UNAVAILABLE, "SQLite online backup is unavailable");
    }
    if (!path || !*path || strcmp(path, ":memory:") == 0) {
        return record(db, KEEL_SQLITE_MISUSE, "SQLite backup requires a destination file");
    }
#ifdef _WIN32
    if (strncmp(path, "\\\\?\\", 4) != 0 && strncmp(path, "\\\\.\\", 4) != 0) {
        // Win32 can trim the destination name while leaving the sidecar probe unchanged.
        char last = path[strlen(path) - 1];
        if (last == '.' || last == ' ' || last == '\\' || last == '/') {
            return record(db, KEEL_SQLITE_CANTOPEN, "SQLite backup requires a Windows filename without trailing dots or spaces");
        }
    }
#endif
    if (!sqlite.sqlite3_randomness) {
        return record(db, KEEL_SQLITE_UNAVAILABLE, "SQLite backup temp file generation is unavailable");
    }
    int status = check_backup_destination(db, path);
    if (status != KEEL_SQLITE_OK) return status;

    /* Each backup owns a separate file on the destination filesystem. */
    /* Keep literal paths beginning with "file:" out of SQLite URI parsing. */
    const char* prefix = strncmp(path, "file:", 5) == 0 ? "./" : "";
    size_t prefix_len = strlen(prefix);
    size_t path_len = strlen(path);
    if (path_len > (SIZE_MAX - BACKUP_SIDECAR_SIZE) / 2 - prefix_len - sizeof(BACKUP_TEMP_SUFFIX)) {
        return record(db, KEEL_SQLITE_NOMEM, NULL);
    }
    backup_temp_t temp = {.path_size = prefix_len + path_len + sizeof(BACKUP_TEMP_SUFFIX)};
    temp.paths_size = temp.path_size * 2 + BACKUP_SIDECAR_SIZE - 1;
    temp.path = keel_rt_audit_malloc(temp.paths_size);
    if (!temp.path) return record(db, KEEL_SQLITE_NOMEM, NULL);
    memcpy(temp.path, prefix, prefix_len);
    memcpy(temp.path + prefix_len, path, path_len);
    memcpy(temp.path + prefix_len + path_len, BACKUP_TEMP_SUFFIX, sizeof(BACKUP_TEMP_SUFFIX));

#if defined(_WIN32)
    status = prepare_backup_paths(&temp, path);
    if (status != KEEL_SQLITE_OK) record(db, status, "could not prepare SQLite backup paths");
#endif
    if (status == KEEL_SQLITE_OK) status = check_backup_sidecars(db, &temp, path);
    if (status != KEEL_SQLITE_OK) {
        cleanup_backup_temp(&temp);
        return status;
    }

    sqlite3* dest = NULL;
    status = create_backup_temp(&temp);
    if (status == KEEL_SQLITE_OK) {
        status = sqlite.sqlite3_open_v2(temp.path, &dest, KEEL_SQLITE_OPEN_READWRITE, NULL);
    }
    if (status == KEEL_SQLITE_OK) {
        status = copy_backup(db, dest);
        if (status == KEEL_SQLITE_OK) status = finish_backup_file(db, dest);
    } else {
        record(db, status, "could not open temporary SQLite backup file");
    }
    if (dest) {
        int close_status = sqlite.sqlite3_close_v2(dest);
        if (status == KEEL_SQLITE_OK && close_status != KEEL_SQLITE_OK) {
            status = record(db, close_status, "could not close temporary SQLite backup database");
        }
    }
    if (temp.created) {
        int cleanup_status = backup_sidecars(&temp, temp.path, true);
        if (status == KEEL_SQLITE_OK && cleanup_status != KEEL_SQLITE_OK) {
            status = record(db, cleanup_status, "could not remove temporary SQLite backup sidecar files");
        }
    }
    if (status == KEEL_SQLITE_OK) status = check_backup_sidecars(db, &temp, path);
    if (status == KEEL_SQLITE_OK) {
        if (publish_backup(&temp, path)) {
            temp.created = false;
        } else {
            status = record(db, KEEL_SQLITE_IOERR, "could not publish SQLite backup");
        }
    }
    cleanup_backup_temp(&temp);
    return status;
}

DB_CALL(int32_t, backup_to, (int64_t handle, const char* path), KEEL_SQLITE_CLOSED, backup_to(db, path))

int32_t keel_sqlite_wal_checkpoint(int64_t handle, int32_t mode, keel_sqlite_checkpoint_frames_t* frames) {
    int log = -1;
    int checkpointed = -1;
    sqlite_db_t* db = lock_handle(handle, DB_SLOT, NULL);
    int status = KEEL_SQLITE_CLOSED;
    if (db) {
        if (mode < KEEL_SQLITE_CHECKPOINT_PASSIVE || mode > KEEL_SQLITE_CHECKPOINT_TRUNCATE) {
            status = record(db, KEEL_SQLITE_MISUSE, "invalid SQLite WAL checkpoint mode");
        } else if (!sqlite.sqlite3_wal_checkpoint_v2) {
            status = record(db, KEEL_SQLITE_UNAVAILABLE, "SQLite WAL checkpoint is unavailable");
        } else {
            status = native_status(db, sqlite.sqlite3_wal_checkpoint_v2(db->native, "main", mode,
                                                                        &log, &checkpointed));
        }
        unlock_db(db);
    }
    if (frames) *frames = (keel_sqlite_checkpoint_frames_t){log, checkpointed};
    return status;
}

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

    stmt->handle = add_slot(db, STMT_SLOT, stmt);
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
STMT_CALL(int32_t, bind_parameter_index, (int64_t handle, const char* name), KEEL_SQLITE_CLOSED,
          name ? sqlite.sqlite3_bind_parameter_index(stmt->native, name) : 0)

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

static int reset_session(sqlite_db_t* db) {
    if (db->row_writer) {
        for (sqlite_statement_t* stmt = db->first; stmt; stmt = stmt->next) {
            if (stmt->handle == db->row_writer) return discard_rows(stmt);
        }
    }
    if (sqlite.sqlite3_get_autocommit(db->native)) return KEEL_SQLITE_OK;
    return native_status(db, sqlite.sqlite3_exec(db->native, "ROLLBACK", NULL, NULL, NULL));
}

DB_CALL(int32_t, reset_session, (int64_t handle), KEEL_SQLITE_CLOSED, reset_session(db))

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

static int64_t open_blob(sqlite_db_t* db, const char* db_name, const char* table,
                         const char* column, int64_t rowid, int32_t read_write) {
    if (!sqlite.sqlite3_blob_open || !sqlite.sqlite3_blob_bytes || !sqlite.sqlite3_blob_read ||
        !sqlite.sqlite3_blob_write || !sqlite.sqlite3_blob_close) {
        record(db, KEEL_SQLITE_UNAVAILABLE, "SQLite incremental BLOB I/O is unavailable");
        return 0;
    }
    if (db->row_writer) {
        collecting_rows(db);
        return 0;
    }
    if (!db_name || !table || !column) {
        record(db, KEEL_SQLITE_MISUSE, "invalid SQLite BLOB identifier");
        return 0;
    }
    sqlite_blob_t* blob = keel_rt_audit_calloc(sizeof(*blob));
    if (!blob) {
        record(db, KEEL_SQLITE_NOMEM, NULL);
        return 0;
    }
    int status = sqlite.sqlite3_blob_open(db->native, db_name, table, column, rowid,
                                          read_write != 0, &blob->native);
    native_status(db, status);
    if (status == KEEL_SQLITE_OK) {
        blob->handle = add_slot(db, BLOB_SLOT, blob);
        if (blob->handle) {
            blob->next = db->first_blob;
            blob->prev_link = &db->first_blob;
            if (blob->next) blob->next->prev_link = &blob->next;
            db->first_blob = blob;
            return blob->handle;
        }
        sqlite.sqlite3_blob_close(blob->native);
        record(db, KEEL_SQLITE_NOMEM, NULL);
    }
    keel_rt_audit_free(blob, sizeof(*blob));
    return 0;
}

static bool blob_range_valid(sqlite_blob_t* blob, int64_t offset, int64_t size) {
    const int64_t length = sqlite.sqlite3_blob_bytes(blob->native);
    return offset >= 0 && offset <= length && size >= 0 && size <= length - offset;
}

static int read_blob(sqlite_db_t* db, sqlite_blob_t* blob, int64_t offset, int64_t size, int64_t buffer) {
    if (!buffer || keel_bytes_is_arena_backed(buffer)) {
        return record(db, KEEL_SQLITE_MISUSE, "SQLite BLOB reads require owned Bytes");
    }
    if (!blob_range_valid(blob, offset, size)) {
        return record(db, KEEL_SQLITE_RANGE, "SQLite BLOB read out of range");
    }
    if (size > keel_bytes_capacity(buffer) && !keel_bytes_reserve(buffer, size - keel_bytes_len(buffer))) {
        return record(db, KEEL_SQLITE_NOMEM, NULL);
    }
    char empty;
    char* data = size ? keel_bytes_data(buffer) : &empty;
    int status = sqlite.sqlite3_blob_read(blob->native, data, (int)size, (int)offset);
    if (status == KEEL_SQLITE_OK) keel_bytes_commit(buffer, size);
    return native_status(db, status);
}

static int write_blob(sqlite_db_t* db, sqlite_blob_t* blob, int64_t offset, int64_t buffer) {
    if (!buffer) return record(db, KEEL_SQLITE_MISUSE, "SQLite BLOB write requires Bytes");
    if (db->row_writer) return collecting_rows(db);
    const int64_t size = keel_bytes_len(buffer);
    if (!blob_range_valid(blob, offset, size)) {
        return record(db, KEEL_SQLITE_RANGE, "SQLite BLOB write out of range");
    }
    if (size && !keel_rt_audit_allow_alloc()) return record(db, KEEL_SQLITE_NOMEM, NULL);
    const char empty = 0;
    const char* data = size ? keel_bytes_data(buffer) : &empty;
    return native_status(db, sqlite.sqlite3_blob_write(blob->native, data, (int)size, (int)offset));
}

DB_CALL(int64_t, blob_open, (int64_t handle, const char* db_name, const char* table,
                            const char* column, int64_t rowid, int32_t read_write), 0,
        open_blob(db, db_name, table, column, rowid, read_write))
BLOB_CALL(int64_t, bytes, (int64_t handle), KEEL_SQLITE_CLOSED, sqlite.sqlite3_blob_bytes(blob->native))
BLOB_CALL(int32_t, read, (int64_t handle, int64_t offset, int64_t size, int64_t buffer), KEEL_SQLITE_CLOSED,
          read_blob(db, blob, offset, size, buffer))
BLOB_CALL(int32_t, write, (int64_t handle, int64_t offset, int64_t buffer), KEEL_SQLITE_CLOSED,
          write_blob(db, blob, offset, buffer))
BLOB_CALL(int32_t, close, (int64_t handle), KEEL_SQLITE_CLOSED, close_blob(db, blob))

#endif
