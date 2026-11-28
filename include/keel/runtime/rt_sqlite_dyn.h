#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KEEL_SQLITE_CLOSED = -2,
    KEEL_SQLITE_UNAVAILABLE = -1,
    KEEL_SQLITE_OK = 0,
    KEEL_SQLITE_ERROR = 1,
    KEEL_SQLITE_BUSY = 5,
    KEEL_SQLITE_LOCKED = 6,
    KEEL_SQLITE_NOMEM = 7,
    KEEL_SQLITE_READONLY = 8,
    KEEL_SQLITE_INTERRUPT = 9,
    KEEL_SQLITE_IOERR = 10,
    KEEL_SQLITE_CORRUPT = 11,
    KEEL_SQLITE_CANTOPEN = 14,
    KEEL_SQLITE_CONSTRAINT = 19,
    KEEL_SQLITE_MISMATCH = 20,
    KEEL_SQLITE_MISUSE = 21,
    KEEL_SQLITE_RANGE = 25,
    KEEL_SQLITE_NOTADB = 26,
    KEEL_SQLITE_ROW = 100,
    KEEL_SQLITE_DONE = 101,
};

enum {
    KEEL_SQLITE_OPEN_READONLY = 0x00000001,
    KEEL_SQLITE_OPEN_READWRITE = 0x00000002,
    KEEL_SQLITE_OPEN_CREATE = 0x00000004,
    KEEL_SQLITE_OPEN_URI = 0x00000040,
};

enum {
    KEEL_SQLITE_CHECKPOINT_PASSIVE = 0,
    KEEL_SQLITE_CHECKPOINT_FULL = 1,
    KEEL_SQLITE_CHECKPOINT_RESTART = 2,
    KEEL_SQLITE_CHECKPOINT_TRUNCATE = 3,
};

enum {
    KEEL_SQLITE_INTEGER = 1,
    KEEL_SQLITE_FLOAT = 2,
    KEEL_SQLITE_TEXT = 3,
    KEEL_SQLITE_BLOB = 4,
    KEEL_SQLITE_NULL = 5,
};

int32_t keel_sqlite_backend_status(void);

/* Runs of related operations on a connection and its statements must be
 * serialized by the caller. Individual bridge calls validate handle generations.
 * Open returns zero on failure. Use db = 0 for this thread's open diagnostic.
 * Close finalizes remaining statements and blobs and rolls back explicit transactions.
 * It returns the first cleanup error even when the database has been closed. */
int64_t keel_sqlite_open(const char* path, int32_t flags);
int32_t keel_sqlite_is_open(int64_t db);
int32_t keel_sqlite_close(int64_t db);
int32_t keel_sqlite_busy_timeout(int64_t db, int64_t ms);
int32_t keel_sqlite_errcode(int64_t db);
int32_t keel_sqlite_extended_errcode(int64_t db);
/* Native error text is copied to thread-local storage, valid until the next diagnostic. */
const char* keel_sqlite_errmsg(int64_t db);
/* Copy the diagnostic into the current Keel memory scope. */
const char* keel_sqlite_error_message(int64_t db);
/* Static message for a returned status, including after a handle is consumed. */
const char* keel_sqlite_status_message(int32_t status);
int32_t keel_sqlite_get_autocommit(int64_t db);
int32_t keel_sqlite_reset_session(int64_t db);
/* May run concurrently with any operation, including close. */
int32_t keel_sqlite_interrupt(int64_t db);
/* Checkpoint main. SQLite reports -1 for counts it cannot determine. */
typedef struct {
    int32_t log_frames;
    int32_t checkpointed_frames;
} keel_sqlite_checkpoint_frames_t;
int32_t keel_sqlite_wal_checkpoint(int64_t db, int32_t mode, keel_sqlite_checkpoint_frames_t* frames);
/* Copy main into a private file and atomically replace the destination on
 * success. Close any destination connections first. BUSY or LOCKED can be
 * retried by the caller. */
int32_t keel_sqlite_backup_to(int64_t db, const char* dest_path);
int64_t keel_sqlite_changes(int64_t db);
int64_t keel_sqlite_total_changes(int64_t db);
int64_t keel_sqlite_last_insert_rowid(int64_t db);

/* Prepare one statement, allowing trailing whitespace, semicolons and comments.
 * Prepare_next is for scripts. Its input and next_offset are byte offsets into
 * the original SQL. A zero handle with an OK diagnostic marks end of script. */
int64_t keel_sqlite_prepare(int64_t db, const char* sql);
int64_t keel_sqlite_prepare_next(int64_t db, const char* sql, int64_t offset);
int64_t keel_sqlite_next_offset(int64_t stmt);
int32_t keel_sqlite_stmt_is_open(int64_t stmt);
int32_t keel_sqlite_bind_parameter_count(int64_t stmt);
/* The name includes its SQLite prefix. Unknown names return zero. */
int32_t keel_sqlite_bind_parameter_index(int64_t stmt, const char* name);
int32_t keel_sqlite_bind_null(int64_t stmt, int64_t index);
int32_t keel_sqlite_bind_int64(int64_t stmt, int64_t index, int64_t value);
int32_t keel_sqlite_bind_double(int64_t stmt, int64_t index, double value);
int32_t keel_sqlite_bind_text(int64_t stmt, int64_t index, const char* text);
int32_t keel_sqlite_bind_blob(int64_t stmt, int64_t index, int64_t buffer);
/* Protect collected autocommit DML rows until Keel has built the result.
 * Begin before stepping and finish after DONE. Abort, finalize or close rolls
 * back an active collection. Other statements cannot prepare or step meanwhile. */
int32_t keel_sqlite_begin_rows(int64_t stmt);
int32_t keel_sqlite_finish_rows(int64_t stmt);
int32_t keel_sqlite_abort_rows(int64_t stmt);
int32_t keel_sqlite_step(int64_t stmt);
/* For incremental row consumers. Starts protection on the first step and
 * finishes it on DONE. Capture diagnostics and abort on a step or row error. */
int32_t keel_sqlite_step_rows(int64_t stmt);
int32_t keel_sqlite_reset(int64_t stmt);
int32_t keel_sqlite_clear_bindings(int64_t stmt);
int32_t keel_sqlite_finalize(int64_t stmt);

/* Columns are zero-based. Read values only after STEP returns ROW.
 * Names, text and blobs replace the contents of caller-owned Bytes.
 * They return zero on success and -1 on error, leaving the buffer unchanged.
 * Text and names include a terminating NUL. Blobs retain their exact length. */
int32_t keel_sqlite_column_count(int64_t stmt);
int32_t keel_sqlite_column_name_into(int64_t stmt, int64_t col, int64_t buffer);
int32_t keel_sqlite_column_type(int64_t stmt, int64_t col);
int64_t keel_sqlite_column_int64(int64_t stmt, int64_t col);
double keel_sqlite_column_double(int64_t stmt, int64_t col);
int32_t keel_sqlite_column_text_into(int64_t stmt, int64_t col, int64_t buffer);
int32_t keel_sqlite_column_blob_into(int64_t stmt, int64_t col, int64_t buffer);
const char* keel_sqlite_text_view(int64_t buffer);

/* Incremental BLOB handles are scoped to their connection. SQLite never
 * resizes the value through a handle. Use an explicit transaction to roll
 * back multiple writes as a unit. Close returns SQLite's commit status and
 * consumes the handle on success or failure. Subsequent calls return CLOSED. */
int64_t keel_sqlite_blob_open(int64_t db, const char* db_name, const char* table,
                              const char* column, int64_t rowid, int32_t read_write);
int32_t keel_sqlite_blob_is_open(int64_t blob);
int64_t keel_sqlite_blob_bytes(int64_t blob);
/* Read replaces the contents of owned Bytes and updates its length on success.
 * Write consumes the existing contents of the caller's buffer directly. */
int32_t keel_sqlite_blob_read(int64_t blob, int64_t offset, int64_t size, int64_t buffer);
int32_t keel_sqlite_blob_write(int64_t blob, int64_t offset, int64_t buffer);
int32_t keel_sqlite_blob_close(int64_t blob);

#ifdef __cplusplus
}
#endif
