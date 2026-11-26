#ifndef KEEL_RUNTIME_RT_SQL_H
#define KEEL_RUNTIME_RT_SQL_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Open returns a positive handle, or 0 on error. A file path names the WAL
 * itself and may have only one open database handle at a time. Paths are
 * UTF-8 on Windows. Close rolls back work and releases the file lock.
 * Finalize each statement, including any remaining after close. */
int64_t keel_sql_open(const char* path);
void keel_sql_close(int64_t db);

/* A transaction is owned by the calling native thread until commit or
 * rollback. Other threads' SQL execution waits for the lease. They cannot
 * commit or roll back the owner's work. Status is 0 on success, -1 on error. */
int64_t keel_sql_begin(int64_t db);
int64_t keel_sql_commit(int64_t db);
int64_t keel_sql_rollback(int64_t db);

/* Prepare parses one statement, returning a positive handle or 0. Object
 * names and types are resolved against the current schema at execution. */
int64_t keel_sql_stmt_prepare(int64_t db, const char* sql);

/* Bindings are one-based, copied by the statement, and persist across
 * executions. '?' takes the next index after the highest index seen so far.
 * A binding error blocks execution until a successful bind. */
void keel_sql_stmt_bind_i64(int64_t stmt, int64_t idx, int64_t val);
void keel_sql_stmt_bind_text(int64_t stmt, int64_t idx, const char* val);

/* Exec returns affected rows (0 for SELECT, DDL, and transaction control),
 * or -1 on error. Step starts a SELECT if necessary and returns 1 for a row,
 * 0 at exhaustion, or -1 on error. Exec always restarts the statement. */
int64_t keel_sql_stmt_exec(int64_t stmt);
int64_t keel_sql_stmt_step(int64_t stmt);

/* Columns are zero-based. BOOL reads as 0 or 1 through col_i64. On error
 * (including NULL or a type mismatch), getters return 0 or "". Borrowed
 * TEXT is valid until the statement is rebound, executed, or finalized.
 * Serialize each statement's bind/exec/step/read sequence across threads. */
int64_t keel_sql_stmt_col_i64(int64_t stmt, int64_t col);
const char* keel_sql_stmt_col_text(int64_t stmt, int64_t col);
void keel_sql_stmt_finalize(int64_t stmt);

/* Most recent SQL operation on this thread, including open (db = 0).
 * The returned string has static storage and is empty on success. */
const char* keel_sql_last_error(int64_t db);

#ifdef __cplusplus
}
#endif

#endif
