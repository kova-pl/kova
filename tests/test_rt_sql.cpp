#include "keel/runtime/rt_sql.h"

#include <array>
#include <barrier>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <future>
#include <iostream>
#include <iterator>
#include <limits>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#ifndef _WIN32
#include <csignal>
#include <sys/resource.h>
#endif

namespace {

namespace fs = std::filesystem;
using namespace std::chrono_literals;

void check(bool condition, const char* expression, int line) {
    if (condition) return;
    std::cerr << "line " << line << ": " << expression << " failed";
    std::string_view error(keel_sql_last_error(0));
    if (!error.empty()) std::cerr << " (" << error << ')';
    std::cerr << '\n';
    std::abort();
}

#define CHECK(...) check((__VA_ARGS__), #__VA_ARGS__, __LINE__)

class Db {
public:
    explicit Db(const char* path = ":memory:") : id(keel_sql_open(path)) { CHECK(id > 0); }
    explicit Db(const fs::path& path) : Db(path.string().c_str()) {}
    ~Db() { close(); }
    Db(const Db&) = delete;
    Db& operator=(const Db&) = delete;

    void close() {
        if (id != 0) keel_sql_close(id);
        id = 0;
    }

    int64_t id;
};

class Stmt {
public:
    Stmt(const Db& db, const char* sql) : id(keel_sql_stmt_prepare(db.id, sql)) { CHECK(id > 0); }
    ~Stmt() { keel_sql_stmt_finalize(id); }
    Stmt(const Stmt&) = delete;
    Stmt& operator=(const Stmt&) = delete;

    void bind(int64_t index, int64_t value) const {
        keel_sql_stmt_bind_i64(id, index, value);
        CHECK(std::string_view(keel_sql_last_error(0)).empty());
    }

    void bind(int64_t index, const char* value) const {
        keel_sql_stmt_bind_text(id, index, value);
        CHECK(std::string_view(keel_sql_last_error(0)).empty());
    }

    int64_t exec() const { return keel_sql_stmt_exec(id); }
    int64_t step() const { return keel_sql_stmt_step(id); }

    int64_t integer(int64_t col = 0) const {
        int64_t value = keel_sql_stmt_col_i64(id, col);
        CHECK(std::string_view(keel_sql_last_error(0)).empty());
        return value;
    }

    std::string text(int64_t col = 0) const {
        const char* value = keel_sql_stmt_col_text(id, col);
        CHECK(std::string_view(keel_sql_last_error(0)).empty());
        return value;
    }

    const int64_t id;
};

class TestDirectory {
public:
    TestDirectory() {
        const auto epoch = std::chrono::steady_clock::now().time_since_epoch().count();
        for (int attempt = 0; attempt < 100; ++attempt) {
            path = "sql-test-" + std::to_string(epoch) + "-" + std::to_string(attempt);
            if (fs::create_directory(path)) return;
        }
        CHECK(false);
    }

    ~TestDirectory() {
        std::error_code error;
        fs::remove_all(path, error);
    }

    fs::path path;
};

int64_t exec(const Db& db, const char* sql) {
    return Stmt(db, sql).exec();
}

int64_t one_int(const Db& db, const char* sql) {
    Stmt query(db, sql);
    CHECK(query.step() == 1);
    int64_t value = query.integer();
    CHECK(query.step() == 0);
    return value;
}

std::vector<int64_t> integers(const Db& db, const char* sql) {
    Stmt query(db, sql);
    std::vector<int64_t> values;
    for (;;) {
        const auto step = query.step();
        CHECK(step >= 0);
        if (!step) return values;
        values.push_back(query.integer());
    }
}

void test_crud_and_binding() {
    Db db;
    CHECK(exec(db, "  CrEaTe TABLE Users (Id INT, Name TEXT, Active BOOL); \n") == 0);
    CHECK(exec(db, "CREATE TABLE IF NOT EXISTS users (irrelevant INT)") == 0);
    CHECK(exec(db, "CREATE TABLE users (id INT)") < 0);

    const std::string hostile = "' OR '1'='1'; DROP TABLE users;--";
    Stmt insert(db, "INSERT INTO USERS (name, active, id) VALUES ($2, ?, $1)");
    insert.bind(1, 2);
    insert.bind(3, 1);
    CHECK(insert.exec() < 0);
    std::string transient = hostile;
    insert.bind(2, transient.c_str());
    transient.assign("the input buffer was changed");
    CHECK(insert.exec() == 1);
    CHECK(exec(db, "INSERT INTO users (id, name, active) VALUES (1, 'O''Reilly', FALSE)") == 1);
    CHECK(exec(db, "INSERT INTO users VALUES (3, 'zero', TRUE)") == 1);
    CHECK(exec(db, "INSERT INTO users (id) VALUES (-9223372036854775808)") == 1);
    CHECK(exec(db, "INSERT INTO users VALUES (+9223372036854775807, '', FALSE)") == 1);

    Stmt find(db, "SELECT name, id, active FROM users WHERE name = ?");
    find.bind(1, hostile.c_str());
    CHECK(find.exec() == 0);
    CHECK(keel_sql_stmt_col_i64(find.id, 1) == 0);
    CHECK(keel_sql_last_error(db.id)[0] != '\0');
    CHECK(find.step() == 1);
    CHECK(find.text(0) == hostile);
    CHECK(find.integer(1) == 2);
    CHECK(find.integer(2) == 1);
    CHECK(keel_sql_stmt_col_i64(find.id, 0) == 0);
    CHECK(keel_sql_last_error(db.id)[0] != '\0');
    CHECK(find.step() == 0);
    CHECK(find.step() == 0);
    CHECK(find.exec() == 0);
    CHECK(find.step() == 1);

    /* Rebinding from the statement's current text must copy before clearing
       the old row, including when it held the only reference to the text. */
    insert.bind(2, "unused");
    CHECK(exec(db, "UPDATE users SET name = 'replacement' WHERE id = 2") == 1);
    find.bind(1, keel_sql_stmt_col_text(find.id, 0));
    CHECK(find.step() == 0);
    find.bind(1, "O'Reilly");
    CHECK(find.step() == 1);
    CHECK(find.text() == "O'Reilly");

    Stmt ordered(db, "SELECT * FROM users WHERE id >= $1 AND id <= $2 AND active != FALSE"
                     " ORDER BY id DESC LIMIT 2");
    ordered.bind(1, 1);
    ordered.bind(2, 10);
    CHECK(ordered.step() == 1 && ordered.integer() == 3 && ordered.text(1) == "zero");
    CHECK(ordered.step() == 1 && ordered.integer() == 2 && ordered.text(1) == "replacement");
    CHECK(ordered.step() == 0);

    CHECK(integers(db, "SELECT id FROM users WHERE id > 0 AND id < 4 ORDER BY name ASC") ==
          std::vector<int64_t>{1, 2, 3});
    CHECK(integers(db, "SELECT id FROM users WHERE id > 0 ORDER BY id DESC LIMIT 2") ==
          std::vector<int64_t>{std::numeric_limits<int64_t>::max(), 3});
    CHECK(integers(db, "SELECT id FROM users ORDER BY id LIMIT 1") ==
          std::vector<int64_t>{std::numeric_limits<int64_t>::min()});
    CHECK(integers(db, "SELECT id FROM users LIMIT 0").empty());

    Stmt update(db, "UPDATE users SET name = $1, active = $2 WHERE id = $3 AND name >= 'zero'");
    update.bind(1, hostile.c_str());
    update.bind(2, int64_t{0});
    update.bind(3, 3);
    CHECK(update.exec() == 1);
    find.bind(1, hostile.c_str());
    CHECK(find.step() == 1 && find.integer(1) == 3 && find.integer(2) == 0);
    CHECK(find.step() == 0);

    Stmt erase(db, "DELETE FROM users WHERE id = $6 AND id <> $1 AND id = $6");
    erase.bind(6, 3);
    erase.bind(1, 2);
    CHECK(erase.exec() == 1);
    CHECK(erase.exec() == 0);
    CHECK(exec(db, "DELETE FROM users WHERE id <= 0") == 1);
    CHECK(exec(db, "DELETE FROM users") == 3);
    CHECK(integers(db, "SELECT id FROM users").empty());
}

void test_rejected_queries() {
    Db db;
    CHECK(exec(db, "CREATE TABLE t (n INT, s TEXT, b BOOL)") == 0);
    for (const char* sql : {
        "", "SELECT n FROM t; DELETE FROM t", "CREATE TABLE t (a INT, A TEXT)",
        "CREATE TABLE t ()", "SELECT n FROM t WHERE n = $0", "SELECT n FROM t LIMIT -1",
        "SELECT n FROM t WHERE n = 9223372036854775808",
        "SELECT n FROM t WHERE n = -9223372036854775809", "SELECT n FROM t WHERE s = 'open",
        "INSERT INTO t (n, s) VALUES (1)", "INSERT INTO t (n) VALUES (1, 'too many')",
        "DELETE FROM t WHERE n == 5", "INSERT INTO t (n) VALUES (5x)",
    }) {
        CHECK(keel_sql_stmt_prepare(db.id, sql) == 0);
        CHECK(keel_sql_last_error(db.id)[0] != '\0');
    }

    CHECK(exec(db, "INSERT INTO t VALUES (1, '', TRUE)") == 1);
    CHECK(exec(db, "INSERT INTO t VALUES (1)") < 0);
    CHECK(exec(db, "INSERT INTO t (n, n) VALUES (1, 2)") < 0);
    CHECK(exec(db, "INSERT INTO t (n) VALUES ('one')") < 0);
    CHECK(exec(db, "UPDATE t SET n = 0, b = 'wrong type'") < 0);
    CHECK(exec(db, "UPDATE t SET n = 2, n = 3") < 0);
    CHECK(exec(db, "DELETE FROM t WHERE nonexistent = 0") < 0);
    CHECK(exec(db, "SELECT n FROM t ORDER BY nonexistent LIMIT 0") < 0);
    CHECK(exec(db, "SELECT nonexistent FROM t") < 0);
    CHECK(exec(db, "SELECT n FROM nonexistent") < 0);
    CHECK(one_int(db, "SELECT n FROM t") == 1);

    Stmt wrong(db, "UPDATE t SET s = $1");
    keel_sql_stmt_bind_text(wrong.id, 0, "wrong parameter");
    CHECK(keel_sql_last_error(db.id)[0] != '\0');
    CHECK(wrong.exec() < 0);
    wrong.bind(1, 2);
    CHECK(wrong.exec() < 0);
    wrong.bind(1, "");
    CHECK(wrong.step() < 0);
    CHECK(wrong.exec() == 1);
    keel_sql_stmt_bind_text(wrong.id, 1, nullptr);
    CHECK(wrong.exec() < 0);
    wrong.bind(1, "good");
    CHECK(wrong.exec() == 1);

    const auto handle = keel_sql_stmt_prepare(db.id, "SELECT n FROM t");
    CHECK(handle > 0);
    keel_sql_stmt_finalize(handle);
    keel_sql_stmt_finalize(handle);
    CHECK(keel_sql_stmt_step(handle) < 0);
    CHECK(keel_sql_stmt_col_text(handle, 0)[0] == '\0');
}

void test_transactions() {
    Db db;
    CHECK(keel_sql_commit(db.id) < 0);
    CHECK(keel_sql_rollback(db.id) < 0);
    CHECK(exec(db, "CREATE TABLE ledger (id INT, label TEXT, active BOOL)") == 0);
    CHECK(exec(db, "INSERT INTO ledger VALUES (1, 'one', TRUE)") == 1);
    CHECK(exec(db, "INSERT INTO ledger VALUES (2, 'two', FALSE)") == 1);

    CHECK(exec(db, "BEGIN TRANSACTION;") == 0);
    CHECK(keel_sql_begin(db.id) < 0);
    CHECK(exec(db, "UPDATE ledger SET label = 'changed', active = FALSE WHERE id = 1") == 1);
    CHECK(exec(db, "DELETE FROM ledger WHERE id = 2") == 1);
    CHECK(exec(db, "INSERT INTO ledger VALUES (3, 'three', TRUE)") == 1);
    CHECK(exec(db, "CREATE TABLE byproduct (id INT)") == 0);
    CHECK(exec(db, "INSERT INTO byproduct VALUES (4)") == 1);
    CHECK(integers(db, "SELECT id FROM ledger ORDER BY id") == std::vector<int64_t>{1, 3});
    Stmt rolled_back_query(db, "SELECT label FROM ledger WHERE id = 1");
    CHECK(rolled_back_query.step() == 1 && rolled_back_query.text() == "changed");
    CHECK(exec(db, "ROLLBACK TRANSACTION") == 0);
    CHECK(rolled_back_query.step() < 0);
    CHECK(rolled_back_query.exec() == 0);
    CHECK(rolled_back_query.step() == 1 && rolled_back_query.text() == "one");
    CHECK(exec(db, "SELECT id FROM byproduct") < 0);
    Stmt restored(db, "SELECT * FROM ledger ORDER BY id");
    CHECK(restored.step() == 1 && restored.integer() == 1 &&
          restored.text(1) == "one" && restored.integer(2) == 1);
    CHECK(restored.step() == 1 && restored.integer() == 2 &&
          restored.text(1) == "two" && restored.integer(2) == 0);
    CHECK(restored.step() == 0);

    CHECK(keel_sql_begin(db.id) == 0);
    CHECK(exec(db, "UPDATE ledger SET id = 11 WHERE id = 1") == 1);
    CHECK(exec(db, "UPDATE ledger SET id = 'bad'") < 0);
    CHECK(exec(db, "COMMIT") == 0);
    CHECK(integers(db, "SELECT id FROM ledger ORDER BY id") == std::vector<int64_t>{2, 11});
}

std::string read_file(const fs::path& path) {
    std::ifstream file(path, std::ios::binary);
    CHECK(file.good());
    return {std::istreambuf_iterator<char>(file), std::istreambuf_iterator<char>()};
}

void write_file(const fs::path& path, std::string_view bytes) {
    std::ofstream file(path, std::ios::binary | std::ios::trunc);
    CHECK(file.good());
    file.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
    file.close();
    CHECK(file.good());
}

void test_wal_recovery(const fs::path& directory) {
    const auto path = directory / "database.wal";
    std::uintmax_t committed_size;
    std::uintmax_t previous_size;
    {
        Db db(path);
        CHECK(keel_sql_open(path.string().c_str()) == 0);
        CHECK(keel_sql_begin(db.id) == 0);
        CHECK(exec(db, "CREATE TABLE t (id INT, name TEXT, flag BOOL)") == 0);
        CHECK(exec(db, "INSERT INTO t VALUES (-9223372036854775808, '猫', TRUE)") == 1);
        CHECK(fs::file_size(path) == 0);
        CHECK(keel_sql_commit(db.id) == 0);
        previous_size = fs::file_size(path);
        CHECK(previous_size > 0);

        CHECK(exec(db, "CREATE TABLE IF NOT EXISTS t (id INT)") == 0);
        CHECK(fs::file_size(path) == previous_size);
        CHECK(keel_sql_begin(db.id) == 0);
        CHECK(exec(db, "UPDATE t SET name = 'durable', flag = FALSE") == 1);
        CHECK(exec(db, "INSERT INTO t (id) VALUES (2)") == 1);
        CHECK(fs::file_size(path) == previous_size);
        CHECK(keel_sql_commit(db.id) == 0);
        committed_size = fs::file_size(path);
        CHECK(committed_size > previous_size);

        CHECK(keel_sql_begin(db.id) == 0);
        CHECK(exec(db, "DELETE FROM t") == 2);
        CHECK(fs::file_size(path) == committed_size);
        Stmt outstanding(db, "SELECT id FROM t");
        const auto old_id = db.id;
        db.close(); // Discards the live transaction and releases the lock.
        CHECK(outstanding.step() < 0);
        CHECK(keel_sql_begin(old_id) < 0);
    }
    CHECK(fs::file_size(path) == committed_size);
    {
        Db rebuilt(path);
        Stmt read(rebuilt, "SELECT * FROM t ORDER BY id");
        CHECK(read.step() == 1 && read.integer() == std::numeric_limits<int64_t>::min());
        CHECK(read.text(1) == "durable" && read.integer(2) == 0);
        CHECK(read.step() == 1 && read.integer() == 2);
        CHECK(keel_sql_stmt_col_i64(read.id, 2) == 0);
        CHECK(keel_sql_last_error(rebuilt.id)[0] != '\0'); // Omitted column is NULL.
        CHECK(read.step() == 0);
    }

    const auto complete = read_file(path);
    const auto torn = directory / "torn.wal";
    const auto record_size = committed_size - previous_size;
    for (auto bytes : std::array<std::uintmax_t, 5>{1, 15, 16, record_size / 2, record_size - 1}) {
        write_file(torn, std::string_view(complete).substr(0, previous_size + bytes));
        {
            Db recovered(torn);
            Stmt old(recovered, "SELECT name, flag FROM t");
            CHECK(old.step() == 1 && old.text() == "猫" && old.integer(1) == 1);
            CHECK(old.step() == 0);
            CHECK(fs::file_size(torn) == previous_size);
            CHECK(exec(recovered, "UPDATE t SET id = 7") == 1);
        }
        Db reopened(torn);
        CHECK(one_int(reopened, "SELECT id FROM t") == 7);
    }

    auto bad_checksum = complete;
    bad_checksum[bad_checksum.size() - 8] ^= 1;
    const auto corrupt = directory / "corrupt.wal";
    write_file(corrupt, bad_checksum);
    CHECK(keel_sql_open(corrupt.string().c_str()) == 0);
    CHECK(std::string_view(keel_sql_last_error(0)).find("checksum") != std::string_view::npos);
    CHECK(read_file(corrupt) == bad_checksum);
}

#ifndef _WIN32
void test_wal_write_failure(const fs::path& directory) {
    const auto path = directory / "write-failure.wal";
    Db db(path);
    CHECK(exec(db, "CREATE TABLE t (id INT)") == 0);
    CHECK(exec(db, "INSERT INTO t VALUES (1)") == 1);
    const auto committed = read_file(path);

    struct rlimit previous {};
    CHECK(getrlimit(RLIMIT_FSIZE, &previous) == 0);
    struct rlimit restricted = previous;
    restricted.rlim_cur = static_cast<rlim_t>(committed.size() + 17);
    CHECK(setrlimit(RLIMIT_FSIZE, &restricted) == 0);
    const auto handler = std::signal(SIGXFSZ, SIG_IGN);
    CHECK(handler != SIG_ERR);

    CHECK(exec(db, "INSERT INTO t VALUES (2)") < 0);
    CHECK(read_file(path) == committed);
    CHECK(one_int(db, "SELECT id FROM t") == 1);
    CHECK(keel_sql_begin(db.id) == 0);
    CHECK(exec(db, "UPDATE t SET id = 3") == 1);
    CHECK(keel_sql_commit(db.id) < 0);
    CHECK(keel_sql_rollback(db.id) == 0);
    CHECK(read_file(path) == committed);
    CHECK(one_int(db, "SELECT id FROM t") == 1);

    CHECK(setrlimit(RLIMIT_FSIZE, &previous) == 0);
    CHECK(std::signal(SIGXFSZ, handler) != SIG_ERR);
    CHECK(exec(db, "UPDATE t SET id = 4") == 1);
    db.close();
    Db reopened(path);
    CHECK(one_int(reopened, "SELECT id FROM t") == 4);
}
#endif

void test_concurrent_transactions() {
    Db db;
    CHECK(exec(db, "CREATE TABLE counter (n INT)") == 0);
    CHECK(exec(db, "INSERT INTO counter VALUES (0)") == 1);

    CHECK(keel_sql_begin(db.id) == 0);
    CHECK(exec(db, "UPDATE counter SET n = 99") == 1);
    std::promise<void> about_to_select;
    auto started = about_to_select.get_future();
    auto observer = std::async(std::launch::async, [&] {
        CHECK(keel_sql_commit(db.id) < 0);
        CHECK(keel_sql_rollback(db.id) < 0);
        about_to_select.set_value();
        return one_int(db, "SELECT n FROM counter");
    });
    CHECK(started.wait_for(5s) == std::future_status::ready);
    CHECK(observer.wait_for(30ms) == std::future_status::timeout);
    CHECK(keel_sql_rollback(db.id) == 0);
    CHECK(observer.wait_for(5s) == std::future_status::ready);
    CHECK(observer.get() == 0);

    constexpr int workers = 6;
    constexpr int iterations = 40;
    std::barrier ready(workers);
    std::vector<std::thread> threads;
    for (int i = 0; i < workers; ++i) {
        threads.emplace_back([&] {
            Stmt read(db, "SELECT n FROM counter");
            Stmt update(db, "UPDATE counter SET n = $1");
            ready.arrive_and_wait();
            for (int txn = 0; txn < iterations; ++txn) {
                CHECK(keel_sql_begin(db.id) == 0);
                CHECK(read.exec() == 0 && read.step() == 1);
                const auto value = read.integer();
                std::this_thread::yield();
                update.bind(1, value + 1);
                CHECK(update.exec() == 1);
                CHECK(keel_sql_commit(db.id) == 0);
            }
        });
    }
    for (auto& thread : threads) thread.join();
    CHECK(one_int(db, "SELECT n FROM counter") == workers * iterations);
}

}  // namespace

int main() {
    test_crud_and_binding();
    test_rejected_queries();
    test_transactions();
    TestDirectory directory;
    test_wal_recovery(directory.path);
#ifndef _WIN32
    test_wal_write_failure(directory.path);
#endif
    test_concurrent_transactions();
    std::cout << "embedded SQL runtime PASS\n";
}
