#ifndef _WIN32
#define _DARWIN_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif

#include "keel/runtime/rt_sql.h"

#include <errno.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>
#endif

static void check(bool condition, const char* expression, int line) {
    if (condition) return;
    fprintf(stderr, "line %d: %s failed", line, expression);
    const char* error = keel_sql_last_error(0);
    if (error[0] != '\0') fprintf(stderr, " (%s)", error);
    fputc('\n', stderr);
    abort();
}

#define CHECK(...) check((__VA_ARGS__), #__VA_ARGS__, __LINE__)
#define COUNT_OF(array) (sizeof(array) / sizeof((array)[0]))

static int64_t open_db(const char* path) {
    int64_t db = keel_sql_open(path);
    CHECK(db > 0);
    return db;
}

static int64_t prepare(int64_t db, const char* sql) {
    int64_t stmt = keel_sql_stmt_prepare(db, sql);
    CHECK(stmt > 0);
    return stmt;
}

static void bind_i64(int64_t stmt, int64_t index, int64_t value) {
    keel_sql_stmt_bind_i64(stmt, index, value);
    CHECK(keel_sql_last_error(0)[0] == '\0');
}

static void bind_text(int64_t stmt, int64_t index, const char* value) {
    keel_sql_stmt_bind_text(stmt, index, value);
    CHECK(keel_sql_last_error(0)[0] == '\0');
}

static int64_t column_i64(int64_t stmt, int64_t col) {
    int64_t value = keel_sql_stmt_col_i64(stmt, col);
    CHECK(keel_sql_last_error(0)[0] == '\0');
    return value;
}

static const char* column_text(int64_t stmt, int64_t col) {
    const char* value = keel_sql_stmt_col_text(stmt, col);
    CHECK(keel_sql_last_error(0)[0] == '\0');
    return value;
}

static int64_t exec_sql(int64_t db, const char* sql) {
    int64_t stmt = prepare(db, sql);
    int64_t result = keel_sql_stmt_exec(stmt);
    keel_sql_stmt_finalize(stmt);
    return result;
}

static int64_t one_int(int64_t db, const char* sql) {
    int64_t query = prepare(db, sql);
    CHECK(keel_sql_stmt_step(query) == 1);
    int64_t value = column_i64(query, 0);
    CHECK(keel_sql_stmt_step(query) == 0);
    keel_sql_stmt_finalize(query);
    return value;
}

static bool integers_equal(int64_t db, const char* sql,
                           const int64_t* expected, size_t count) {
    int64_t query = prepare(db, sql);
    bool equal = true;
    size_t index = 0;
    for (;;) {
        int64_t step = keel_sql_stmt_step(query);
        CHECK(step >= 0);
        if (step == 0) break;
        int64_t value = column_i64(query, 0);
        if (index >= count || value != expected[index]) equal = false;
        ++index;
    }
    keel_sql_stmt_finalize(query);
    return equal && index == count;
}

static void test_crud_and_binding(void) {
    int64_t db = open_db(":memory:");
    CHECK(exec_sql(db, "  CrEaTe TABLE Users (Id INT, Name TEXT, Active BOOL); \n") == 0);
    CHECK(exec_sql(db, "CREATE TABLE IF NOT EXISTS users (irrelevant INT)") == 0);
    CHECK(exec_sql(db, "CREATE TABLE users (id INT)") < 0);

    const char hostile[] = "' OR '1'='1'; DROP TABLE users;--";
    int64_t insert = prepare(db, "INSERT INTO USERS (name, active, id) VALUES ($2, ?, $1)");
    bind_i64(insert, 1, 2);
    bind_i64(insert, 3, 1);
    CHECK(keel_sql_stmt_exec(insert) < 0);
    char transient[sizeof(hostile)];
    memcpy(transient, hostile, sizeof(hostile));
    bind_text(insert, 2, transient);
    const char replacement[] = "the input buffer was changed";
    memcpy(transient, replacement, sizeof(replacement));
    CHECK(keel_sql_stmt_exec(insert) == 1);
    CHECK(exec_sql(db, "INSERT INTO users (id, name, active) VALUES (1, 'O''Reilly', FALSE)") == 1);
    CHECK(exec_sql(db, "INSERT INTO users VALUES (3, 'zero', TRUE)") == 1);
    CHECK(exec_sql(db, "INSERT INTO users (id) VALUES (-9223372036854775808)") == 1);
    CHECK(exec_sql(db, "INSERT INTO users VALUES (+9223372036854775807, '', FALSE)") == 1);

    int64_t find = prepare(db, "SELECT name, id, active FROM users WHERE name = ?");
    bind_text(find, 1, hostile);
    CHECK(keel_sql_stmt_exec(find) == 0);
    CHECK(keel_sql_stmt_col_i64(find, 1) == 0);
    CHECK(keel_sql_last_error(db)[0] != '\0');
    CHECK(keel_sql_stmt_step(find) == 1);
    CHECK(strcmp(column_text(find, 0), hostile) == 0);
    CHECK(column_i64(find, 1) == 2);
    CHECK(column_i64(find, 2) == 1);
    CHECK(keel_sql_stmt_col_i64(find, 0) == 0);
    CHECK(keel_sql_last_error(db)[0] != '\0');
    CHECK(keel_sql_stmt_step(find) == 0);
    CHECK(keel_sql_stmt_step(find) == 0);
    CHECK(keel_sql_stmt_exec(find) == 0);
    CHECK(keel_sql_stmt_step(find) == 1);

    /* Rebinding from the statement's current text must copy before clearing
       the old row, including when it held the only reference to the text. */
    bind_text(insert, 2, "unused");
    CHECK(exec_sql(db, "UPDATE users SET name = 'replacement' WHERE id = 2") == 1);
    bind_text(find, 1, keel_sql_stmt_col_text(find, 0));
    CHECK(keel_sql_stmt_step(find) == 0);
    bind_text(find, 1, "O'Reilly");
    CHECK(keel_sql_stmt_step(find) == 1);
    CHECK(strcmp(column_text(find, 0), "O'Reilly") == 0);

    int64_t ordered = prepare(db, "SELECT * FROM users WHERE id >= $1 AND id <= $2 AND active != FALSE"
                                  " ORDER BY id DESC LIMIT 2");
    bind_i64(ordered, 1, 1);
    bind_i64(ordered, 2, 10);
    CHECK(keel_sql_stmt_step(ordered) == 1 && column_i64(ordered, 0) == 3 &&
          strcmp(column_text(ordered, 1), "zero") == 0);
    CHECK(keel_sql_stmt_step(ordered) == 1 && column_i64(ordered, 0) == 2 &&
          strcmp(column_text(ordered, 1), "replacement") == 0);
    CHECK(keel_sql_stmt_step(ordered) == 0);

    CHECK(integers_equal(db, "SELECT id FROM users WHERE id > 0 AND id < 4 ORDER BY name ASC",
                         (const int64_t[]){1, 2, 3}, 3));
    CHECK(integers_equal(db, "SELECT id FROM users WHERE id > 0 ORDER BY id DESC LIMIT 2",
                         (const int64_t[]){INT64_MAX, 3}, 2));
    CHECK(integers_equal(db, "SELECT id FROM users ORDER BY id LIMIT 1",
                         (const int64_t[]){INT64_MIN}, 1));
    CHECK(integers_equal(db, "SELECT id FROM users LIMIT 0", NULL, 0));

    int64_t update = prepare(db, "UPDATE users SET name = $1, active = $2 WHERE id = $3 AND name >= 'zero'");
    bind_text(update, 1, hostile);
    bind_i64(update, 2, 0);
    bind_i64(update, 3, 3);
    CHECK(keel_sql_stmt_exec(update) == 1);
    bind_text(find, 1, hostile);
    CHECK(keel_sql_stmt_step(find) == 1 && column_i64(find, 1) == 3 && column_i64(find, 2) == 0);
    CHECK(keel_sql_stmt_step(find) == 0);

    int64_t erase = prepare(db, "DELETE FROM users WHERE id = $6 AND id <> $1 AND id = $6");
    bind_i64(erase, 6, 3);
    bind_i64(erase, 1, 2);
    CHECK(keel_sql_stmt_exec(erase) == 1);
    CHECK(keel_sql_stmt_exec(erase) == 0);
    CHECK(exec_sql(db, "DELETE FROM users WHERE id <= 0") == 1);
    CHECK(exec_sql(db, "DELETE FROM users") == 3);
    CHECK(integers_equal(db, "SELECT id FROM users", NULL, 0));

    keel_sql_stmt_finalize(erase);
    keel_sql_stmt_finalize(update);
    keel_sql_stmt_finalize(ordered);
    keel_sql_stmt_finalize(find);
    keel_sql_stmt_finalize(insert);
    keel_sql_close(db);
}

static void test_rejected_queries(void) {
    int64_t db = open_db(":memory:");
    CHECK(exec_sql(db, "CREATE TABLE t (n INT, s TEXT, b BOOL)") == 0);
    const char* const rejected[] = {
        "", "SELECT n FROM t; DELETE FROM t", "CREATE TABLE t (a INT, A TEXT)",
        "CREATE TABLE t ()", "SELECT n FROM t WHERE n = $0", "SELECT n FROM t LIMIT -1",
        "SELECT n FROM t WHERE n = 9223372036854775808",
        "SELECT n FROM t WHERE n = -9223372036854775809", "SELECT n FROM t WHERE s = 'open",
        "INSERT INTO t (n, s) VALUES (1)", "INSERT INTO t (n) VALUES (1, 'too many')",
        "DELETE FROM t WHERE n == 5", "INSERT INTO t (n) VALUES (5x)",
    };
    for (size_t i = 0; i < COUNT_OF(rejected); ++i) {
        CHECK(keel_sql_stmt_prepare(db, rejected[i]) == 0);
        CHECK(keel_sql_last_error(db)[0] != '\0');
    }

    CHECK(exec_sql(db, "INSERT INTO t VALUES (1, '', TRUE)") == 1);
    CHECK(exec_sql(db, "INSERT INTO t VALUES (1)") < 0);
    CHECK(exec_sql(db, "INSERT INTO t (n, n) VALUES (1, 2)") < 0);
    CHECK(exec_sql(db, "INSERT INTO t (n) VALUES ('one')") < 0);
    CHECK(exec_sql(db, "UPDATE t SET n = 0, b = 'wrong type'") < 0);
    CHECK(exec_sql(db, "UPDATE t SET n = 2, n = 3") < 0);
    CHECK(exec_sql(db, "DELETE FROM t WHERE nonexistent = 0") < 0);
    CHECK(exec_sql(db, "SELECT n FROM t ORDER BY nonexistent LIMIT 0") < 0);
    CHECK(exec_sql(db, "SELECT nonexistent FROM t") < 0);
    CHECK(exec_sql(db, "SELECT n FROM nonexistent") < 0);
    CHECK(one_int(db, "SELECT n FROM t") == 1);

    int64_t wrong = prepare(db, "UPDATE t SET s = $1");
    keel_sql_stmt_bind_text(wrong, 0, "wrong parameter");
    CHECK(keel_sql_last_error(db)[0] != '\0');
    CHECK(keel_sql_stmt_exec(wrong) < 0);
    bind_i64(wrong, 1, 2);
    CHECK(keel_sql_stmt_exec(wrong) < 0);
    bind_text(wrong, 1, "");
    CHECK(keel_sql_stmt_step(wrong) < 0);
    CHECK(keel_sql_stmt_exec(wrong) == 1);
    keel_sql_stmt_bind_text(wrong, 1, NULL);
    CHECK(keel_sql_stmt_exec(wrong) < 0);
    bind_text(wrong, 1, "good");
    CHECK(keel_sql_stmt_exec(wrong) == 1);

    int64_t handle = keel_sql_stmt_prepare(db, "SELECT n FROM t");
    CHECK(handle > 0);
    keel_sql_stmt_finalize(handle);
    keel_sql_stmt_finalize(handle);
    CHECK(keel_sql_stmt_step(handle) < 0);
    CHECK(keel_sql_stmt_col_text(handle, 0)[0] == '\0');

    keel_sql_stmt_finalize(wrong);
    keel_sql_close(db);
}

static void test_transactions(void) {
    int64_t db = open_db(":memory:");
    CHECK(keel_sql_commit(db) < 0);
    CHECK(keel_sql_rollback(db) < 0);
    CHECK(exec_sql(db, "CREATE TABLE ledger (id INT, label TEXT, active BOOL)") == 0);
    CHECK(exec_sql(db, "INSERT INTO ledger VALUES (1, 'one', TRUE)") == 1);
    CHECK(exec_sql(db, "INSERT INTO ledger VALUES (2, 'two', FALSE)") == 1);

    CHECK(exec_sql(db, "BEGIN TRANSACTION;") == 0);
    CHECK(keel_sql_begin(db) < 0);
    CHECK(exec_sql(db, "UPDATE ledger SET label = 'changed', active = FALSE WHERE id = 1") == 1);
    CHECK(exec_sql(db, "DELETE FROM ledger WHERE id = 2") == 1);
    CHECK(exec_sql(db, "INSERT INTO ledger VALUES (3, 'three', TRUE)") == 1);
    CHECK(exec_sql(db, "CREATE TABLE byproduct (id INT)") == 0);
    CHECK(exec_sql(db, "INSERT INTO byproduct VALUES (4)") == 1);
    CHECK(integers_equal(db, "SELECT id FROM ledger ORDER BY id", (const int64_t[]){1, 3}, 2));
    int64_t rolled_back_query = prepare(db, "SELECT label FROM ledger WHERE id = 1");
    CHECK(keel_sql_stmt_step(rolled_back_query) == 1 &&
          strcmp(column_text(rolled_back_query, 0), "changed") == 0);
    CHECK(exec_sql(db, "ROLLBACK TRANSACTION") == 0);
    CHECK(keel_sql_stmt_step(rolled_back_query) < 0);
    CHECK(keel_sql_stmt_exec(rolled_back_query) == 0);
    CHECK(keel_sql_stmt_step(rolled_back_query) == 1 &&
          strcmp(column_text(rolled_back_query, 0), "one") == 0);
    CHECK(exec_sql(db, "SELECT id FROM byproduct") < 0);
    int64_t restored = prepare(db, "SELECT * FROM ledger ORDER BY id");
    CHECK(keel_sql_stmt_step(restored) == 1 && column_i64(restored, 0) == 1 &&
          strcmp(column_text(restored, 1), "one") == 0 && column_i64(restored, 2) == 1);
    CHECK(keel_sql_stmt_step(restored) == 1 && column_i64(restored, 0) == 2 &&
          strcmp(column_text(restored, 1), "two") == 0 && column_i64(restored, 2) == 0);
    CHECK(keel_sql_stmt_step(restored) == 0);

    CHECK(keel_sql_begin(db) == 0);
    CHECK(exec_sql(db, "UPDATE ledger SET id = 11 WHERE id = 1") == 1);
    CHECK(exec_sql(db, "UPDATE ledger SET id = 'bad'") < 0);
    CHECK(exec_sql(db, "COMMIT") == 0);
    CHECK(integers_equal(db, "SELECT id FROM ledger ORDER BY id", (const int64_t[]){2, 11}, 2));

    keel_sql_stmt_finalize(restored);
    keel_sql_stmt_finalize(rolled_back_query);
    keel_sql_close(db);
}

typedef struct {
    unsigned char* data;
    size_t size;
} Bytes;

static size_t file_size(const char* path) {
#ifdef _WIN32
    struct _stat64 status;
    CHECK(_stat64(path, &status) == 0);
#else
    struct stat status;
    CHECK(stat(path, &status) == 0);
#endif
    CHECK(status.st_size >= 0 && (uintmax_t)status.st_size <= SIZE_MAX);
    return (size_t)status.st_size;
}

static Bytes read_file(const char* path) {
    FILE* file = fopen(path, "rb");
    CHECK(file != NULL);
    size_t size = file_size(path);
    unsigned char* data = malloc(size == 0 ? 1 : size);
    CHECK(data != NULL);
    CHECK(fread(data, 1, size, file) == size);
    CHECK(fgetc(file) == EOF && !ferror(file));
    CHECK(fclose(file) == 0);
    return (Bytes){data, size};
}

static void write_file(const char* path, const unsigned char* data, size_t size) {
    FILE* file = fopen(path, "wb");
    CHECK(file != NULL);
    CHECK(fwrite(data, 1, size, file) == size);
    CHECK(fclose(file) == 0);
}

static bool file_equals(const char* path, Bytes expected) {
    Bytes actual = read_file(path);
    bool equal = actual.size == expected.size && memcmp(actual.data, expected.data, actual.size) == 0;
    free(actual.data);
    return equal;
}

static void test_wal_recovery(const char* path, const char* torn, const char* corrupt) {
    size_t previous_size;
    size_t committed_size;
    {
        int64_t db = open_db(path);
        CHECK(keel_sql_open(path) == 0);
        CHECK(keel_sql_begin(db) == 0);
        CHECK(exec_sql(db, "CREATE TABLE t (id INT, name TEXT, flag BOOL)") == 0);
        CHECK(exec_sql(db, "INSERT INTO t VALUES (-9223372036854775808, '猫', TRUE)") == 1);
        CHECK(file_size(path) == 0);
        CHECK(keel_sql_commit(db) == 0);
        previous_size = file_size(path);
        CHECK(previous_size > 0);

        CHECK(exec_sql(db, "CREATE TABLE IF NOT EXISTS t (id INT)") == 0);
        CHECK(file_size(path) == previous_size);
        CHECK(keel_sql_begin(db) == 0);
        CHECK(exec_sql(db, "UPDATE t SET name = 'durable', flag = FALSE") == 1);
        CHECK(exec_sql(db, "INSERT INTO t (id) VALUES (2)") == 1);
        CHECK(file_size(path) == previous_size);
        CHECK(keel_sql_commit(db) == 0);
        committed_size = file_size(path);
        CHECK(committed_size > previous_size);

        CHECK(keel_sql_begin(db) == 0);
        CHECK(exec_sql(db, "DELETE FROM t") == 2);
        CHECK(file_size(path) == committed_size);
        int64_t outstanding = prepare(db, "SELECT id FROM t");
        keel_sql_close(db); /* Discards the live transaction and releases the lock. */
        CHECK(keel_sql_stmt_step(outstanding) < 0);
        CHECK(keel_sql_begin(db) < 0);
        keel_sql_stmt_finalize(outstanding);
    }
    CHECK(file_size(path) == committed_size);
    {
        int64_t rebuilt = open_db(path);
        int64_t read = prepare(rebuilt, "SELECT * FROM t ORDER BY id");
        CHECK(keel_sql_stmt_step(read) == 1 && column_i64(read, 0) == INT64_MIN);
        CHECK(strcmp(column_text(read, 1), "durable") == 0 && column_i64(read, 2) == 0);
        CHECK(keel_sql_stmt_step(read) == 1 && column_i64(read, 0) == 2);
        CHECK(keel_sql_stmt_col_i64(read, 2) == 0);
        CHECK(keel_sql_last_error(rebuilt)[0] != '\0'); /* Omitted column is NULL. */
        CHECK(keel_sql_stmt_step(read) == 0);
        keel_sql_stmt_finalize(read);
        keel_sql_close(rebuilt);
    }

    Bytes complete = read_file(path);
    size_t record_size = committed_size - previous_size;
    const size_t lengths[] = {1, 15, 16, record_size / 2, record_size - 1};
    CHECK(complete.size == committed_size && complete.size >= 8);
    for (size_t i = 0; i < COUNT_OF(lengths); ++i) {
        size_t size = previous_size + lengths[i];
        if (size > complete.size) size = complete.size;
        write_file(torn, complete.data, size);
        {
            int64_t recovered = open_db(torn);
            int64_t old = prepare(recovered, "SELECT name, flag FROM t");
            CHECK(keel_sql_stmt_step(old) == 1 && strcmp(column_text(old, 0), "猫") == 0 &&
                  column_i64(old, 1) == 1);
            CHECK(keel_sql_stmt_step(old) == 0);
            CHECK(file_size(torn) == previous_size);
            CHECK(exec_sql(recovered, "UPDATE t SET id = 7") == 1);
            keel_sql_stmt_finalize(old);
            keel_sql_close(recovered);
        }
        int64_t reopened = open_db(torn);
        CHECK(one_int(reopened, "SELECT id FROM t") == 7);
        keel_sql_close(reopened);
    }

    complete.data[complete.size - 8] ^= 1;
    write_file(corrupt, complete.data, complete.size);
    CHECK(keel_sql_open(corrupt) == 0);
    CHECK(strstr(keel_sql_last_error(0), "checksum") != NULL);
    CHECK(file_equals(corrupt, complete));
    free(complete.data);
}

#ifndef _WIN32
static void test_wal_write_failure(const char* path) {
    int64_t db = open_db(path);
    CHECK(exec_sql(db, "CREATE TABLE t (id INT)") == 0);
    CHECK(exec_sql(db, "INSERT INTO t VALUES (1)") == 1);
    Bytes committed = read_file(path);

    struct rlimit previous;
    CHECK(getrlimit(RLIMIT_FSIZE, &previous) == 0);
    struct rlimit restricted = previous;
    restricted.rlim_cur = (rlim_t)(committed.size + 17);
    CHECK(setrlimit(RLIMIT_FSIZE, &restricted) == 0);
    void (*handler)(int) = signal(SIGXFSZ, SIG_IGN);
    CHECK(handler != SIG_ERR);

    CHECK(exec_sql(db, "INSERT INTO t VALUES (2)") < 0);
    CHECK(file_equals(path, committed));
    CHECK(one_int(db, "SELECT id FROM t") == 1);
    CHECK(keel_sql_begin(db) == 0);
    CHECK(exec_sql(db, "UPDATE t SET id = 3") == 1);
    CHECK(keel_sql_commit(db) < 0);
    CHECK(keel_sql_rollback(db) == 0);
    CHECK(file_equals(path, committed));
    CHECK(one_int(db, "SELECT id FROM t") == 1);

    CHECK(setrlimit(RLIMIT_FSIZE, &previous) == 0);
    CHECK(signal(SIGXFSZ, handler) != SIG_ERR);
    CHECK(exec_sql(db, "UPDATE t SET id = 4") == 1);
    keel_sql_close(db);
    int64_t reopened = open_db(path);
    CHECK(one_int(reopened, "SELECT id FROM t") == 4);
    keel_sql_close(reopened);
    free(committed.data);
}
#endif

/* The observer and worker barrier share a condition variable. Every wait
   checks its predicate under the mutex, including after a spurious wakeup. */
#ifdef _WIN32
typedef struct {
    SRWLOCK mutex;
    CONDITION_VARIABLE cond;
} Sync;

typedef HANDLE Thread;
#define THREAD_ENTRY DWORD WINAPI

static void sync_init(Sync* sync) {
    InitializeSRWLock(&sync->mutex);
    InitializeConditionVariable(&sync->cond);
}

static void sync_destroy(Sync* sync) { (void)sync; }
static void sync_lock(Sync* sync) { AcquireSRWLockExclusive(&sync->mutex); }
static void sync_unlock(Sync* sync) { ReleaseSRWLockExclusive(&sync->mutex); }
static void sync_broadcast(Sync* sync) { WakeAllConditionVariable(&sync->cond); }
static uint64_t monotonic_ms(void) { return GetTickCount64(); }

static bool sync_wait(Sync* sync, uint64_t deadline_ms) {
    DWORD timeout = INFINITE;
    if (deadline_ms != 0) {
        uint64_t now = monotonic_ms();
        if (now >= deadline_ms) return false;
        timeout = (DWORD)(deadline_ms - now);
    }
    if (SleepConditionVariableSRW(&sync->cond, &sync->mutex, timeout, 0)) return true;
    CHECK(deadline_ms != 0 && GetLastError() == ERROR_TIMEOUT);
    return false;
}

static Thread start_thread(LPTHREAD_START_ROUTINE entry, void* arg) {
    Thread thread = CreateThread(NULL, 0, entry, arg, 0, NULL);
    CHECK(thread != NULL);
    return thread;
}

static void join_thread(Thread thread) {
    CHECK(WaitForSingleObject(thread, INFINITE) == WAIT_OBJECT_0);
    CHECK(CloseHandle(thread));
}

static void yield_thread(void) { Sleep(0); }
#else
typedef struct {
    pthread_mutex_t mutex;
    pthread_cond_t cond;
} Sync;

typedef pthread_t Thread;
#define THREAD_ENTRY void*

static void sync_init(Sync* sync) {
    CHECK(pthread_mutex_init(&sync->mutex, NULL) == 0);
#ifdef __APPLE__
    CHECK(pthread_cond_init(&sync->cond, NULL) == 0);
#else
    pthread_condattr_t attrs;
    CHECK(pthread_condattr_init(&attrs) == 0);
    CHECK(pthread_condattr_setclock(&attrs, CLOCK_MONOTONIC) == 0);
    CHECK(pthread_cond_init(&sync->cond, &attrs) == 0);
    CHECK(pthread_condattr_destroy(&attrs) == 0);
#endif
}

static void sync_destroy(Sync* sync) {
    CHECK(pthread_cond_destroy(&sync->cond) == 0);
    CHECK(pthread_mutex_destroy(&sync->mutex) == 0);
}

static void sync_lock(Sync* sync) { CHECK(pthread_mutex_lock(&sync->mutex) == 0); }
static void sync_unlock(Sync* sync) { CHECK(pthread_mutex_unlock(&sync->mutex) == 0); }
static void sync_broadcast(Sync* sync) { CHECK(pthread_cond_broadcast(&sync->cond) == 0); }

static uint64_t monotonic_ms(void) {
    struct timespec now;
    CHECK(clock_gettime(CLOCK_MONOTONIC, &now) == 0);
    return (uint64_t)now.tv_sec * 1000 + (uint64_t)now.tv_nsec / 1000000;
}

static bool sync_wait(Sync* sync, uint64_t deadline_ms) {
    if (deadline_ms == 0) {
        CHECK(pthread_cond_wait(&sync->cond, &sync->mutex) == 0);
        return true;
    }
    uint64_t wait_ms = deadline_ms;
#ifdef __APPLE__
    uint64_t now = monotonic_ms();
    if (now >= deadline_ms) return false;
    wait_ms -= now;
#endif
    struct timespec time = {(time_t)(wait_ms / 1000), (long)(wait_ms % 1000) * 1000000L};
#ifdef __APPLE__
    int result = pthread_cond_timedwait_relative_np(&sync->cond, &sync->mutex, &time);
#else
    int result = pthread_cond_timedwait(&sync->cond, &sync->mutex, &time);
#endif
    CHECK(result == 0 || result == ETIMEDOUT);
    return result == 0;
}

static Thread start_thread(void* (*entry)(void*), void* arg) {
    Thread thread;
    CHECK(pthread_create(&thread, NULL, entry, arg) == 0);
    return thread;
}

static void join_thread(Thread thread) { CHECK(pthread_join(thread, NULL) == 0); }
static void yield_thread(void) { sched_yield(); }
#endif

static bool wait_for_flag(Sync* sync, const bool* flag, unsigned timeout_ms) {
    uint64_t deadline = monotonic_ms() + timeout_ms;
    sync_lock(sync);
    while (!*flag && sync_wait(sync, deadline)) {}
    bool ready = *flag;
    sync_unlock(sync);
    return ready;
}

enum { WORKERS = 6, ITERATIONS = 40 };

typedef struct {
    int64_t db;
    Sync sync;
    bool observer_started;
    bool observer_finished;
    int64_t observed_value;
    int workers_ready;
} ConcurrentTest;

static THREAD_ENTRY observe_transaction(void* arg) {
    ConcurrentTest* test = arg;
    CHECK(keel_sql_commit(test->db) < 0);
    CHECK(keel_sql_rollback(test->db) < 0);
    sync_lock(&test->sync);
    test->observer_started = true;
    sync_broadcast(&test->sync);
    sync_unlock(&test->sync);

    int64_t value = one_int(test->db, "SELECT n FROM counter");
    sync_lock(&test->sync);
    test->observed_value = value;
    test->observer_finished = true;
    sync_broadcast(&test->sync);
    sync_unlock(&test->sync);
    return 0;
}

static THREAD_ENTRY increment_counter(void* arg) {
    ConcurrentTest* test = arg;
    int64_t db = test->db;
    int64_t read = prepare(db, "SELECT n FROM counter");
    int64_t update = prepare(db, "UPDATE counter SET n = $1");

    sync_lock(&test->sync);
    if (++test->workers_ready == WORKERS) sync_broadcast(&test->sync);
    while (test->workers_ready < WORKERS) sync_wait(&test->sync, 0);
    sync_unlock(&test->sync);

    for (int txn = 0; txn < ITERATIONS; ++txn) {
        CHECK(keel_sql_begin(db) == 0);
        CHECK(keel_sql_stmt_exec(read) == 0 && keel_sql_stmt_step(read) == 1);
        int64_t value = column_i64(read, 0);
        yield_thread();
        bind_i64(update, 1, value + 1);
        CHECK(keel_sql_stmt_exec(update) == 1);
        CHECK(keel_sql_commit(db) == 0);
    }
    keel_sql_stmt_finalize(update);
    keel_sql_stmt_finalize(read);
    return 0;
}

static void test_concurrent_transactions(void) {
    int64_t db = open_db(":memory:");
    CHECK(exec_sql(db, "CREATE TABLE counter (n INT)") == 0);
    CHECK(exec_sql(db, "INSERT INTO counter VALUES (0)") == 1);

    CHECK(keel_sql_begin(db) == 0);
    CHECK(exec_sql(db, "UPDATE counter SET n = 99") == 1);
    ConcurrentTest test = {.db = db};
    sync_init(&test.sync);
    Thread observer = start_thread(observe_transaction, &test);
    CHECK(wait_for_flag(&test.sync, &test.observer_started, 5000));
    CHECK(!wait_for_flag(&test.sync, &test.observer_finished, 30));
    CHECK(keel_sql_rollback(db) == 0);
    CHECK(wait_for_flag(&test.sync, &test.observer_finished, 5000));
    join_thread(observer);
    CHECK(test.observed_value == 0);

    Thread threads[WORKERS];
    for (size_t i = 0; i < COUNT_OF(threads); ++i) {
        threads[i] = start_thread(increment_counter, &test);
    }
    for (size_t i = 0; i < COUNT_OF(threads); ++i) join_thread(threads[i]);
    CHECK(one_int(db, "SELECT n FROM counter") == WORKERS * ITERATIONS);
    sync_destroy(&test.sync);
    keel_sql_close(db);
}

enum { DIRECTORY_CAPACITY = 64, PATH_CAPACITY = 128 };

static void make_test_directory(char directory[DIRECTORY_CAPACITY]) {
#ifdef _WIN32
    for (int attempt = 0; attempt < 100; ++attempt) {
        int n = snprintf(directory, DIRECTORY_CAPACITY, "sql-test-%lu-%d",
                         (unsigned long)GetCurrentProcessId(), attempt);
        CHECK(n >= 0 && n < DIRECTORY_CAPACITY);
        if (CreateDirectoryA(directory, NULL)) return;
        CHECK(GetLastError() == ERROR_ALREADY_EXISTS);
    }
    CHECK(false);
#else
    memcpy(directory, "sql-test-XXXXXX", sizeof("sql-test-XXXXXX"));
    CHECK(mkdtemp(directory) != NULL);
#endif
}

static void wal_path(char path[PATH_CAPACITY], const char* directory, const char* name) {
    int n = snprintf(path, PATH_CAPACITY, "%s/%s", directory, name);
    CHECK(n >= 0 && n < PATH_CAPACITY);
}

int main(void) {
    test_crud_and_binding();
    test_rejected_queries();
    test_transactions();

    char directory[DIRECTORY_CAPACITY];
    make_test_directory(directory);
    char database[PATH_CAPACITY], torn[PATH_CAPACITY], corrupt[PATH_CAPACITY];
    wal_path(database, directory, "database.wal");
    wal_path(torn, directory, "torn.wal");
    wal_path(corrupt, directory, "corrupt.wal");
    test_wal_recovery(database, torn, corrupt);
#ifndef _WIN32
    char write_failure[PATH_CAPACITY];
    wal_path(write_failure, directory, "write-failure.wal");
    test_wal_write_failure(write_failure);
#endif
    test_concurrent_transactions();
    puts("embedded SQL runtime PASS");

    CHECK(remove(database) == 0);
    CHECK(remove(torn) == 0);
    CHECK(remove(corrupt) == 0);
#ifdef _WIN32
    CHECK(RemoveDirectoryA(directory));
#else
    CHECK(remove(write_failure) == 0);
    CHECK(rmdir(directory) == 0);
#endif
    return 0;
}
