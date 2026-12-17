# Kova Web + SQLite3 REST Service (`examples/web_sqlite_service`)

一个基于 Kova 原生 `std.http`、`std.json` 与系统 `libsqlite3` FFI 构建的生产级 RESTful JSON 任务管理服务示例。  
A production-grade RESTful JSON Task API built in Kova using `std.http`, `std.json`, and a safe RAII `libsqlite3` C FFI layer.

---

## 架构与语言特性亮点 / Architecture & Highlights

| File | Responsibility | Kova Idioms Demonstrated |
| --- | --- | --- |
| `mod.kova` | Package manifest (`allow_experimental: ["std.http"]`) | Multi-file package manifest |
| `src/sqlite.kova` | Safe `libsqlite3` FFI wrapper (`SqliteDb`, `SqliteStmt`, `DbError`) | `extern "C"`, `@io` effect annotations, `defer` RAII handle cleanup, `SQLITE_TRANSIENT` (`-1`) safe text binding, WAL + `busy_timeout=5000` |
| `src/domain.kova` | Pure domain types (`Task`, `TaskStatus`, `AppError`) & strict validation | Pure functions (no `@io`), tagged enums, exhaustive `match`, `@unique` `TaskPage` with `Drop` |
| `src/repo.kova` | Transactional SQLite repository (`init_schema`, CRUD, stats) | 100% static parameterized SQL (`?1..`), `BEGIN IMMEDIATE` + `defer rollback`, optimistic concurrency control (`WHERE id = ? AND version = ?`) |
| `src/api.kova` | HTTP/JSON routing, codecs, 64 KiB body cap, structured access logs | `std.http`, `std.json` (`JsonCursor` + `JsonBuilder`), affine `move` semantics, uniform JSON error envelope |
| `src/main.kova` | Env configuration (`KOVA_HOST`, `KOVA_PORT`, `KOVA_DB_PATH`) & HTTP/1.1 keep-alive serve loop | `std.process.env_get`, `HttpServer.bind`, per-connection keep-alive loop |
| `verify_e2e.py` | Automated build + live HTTP + SQLi + WAL restart durability test suite | 27 live assertions covering debug & `--release` builds |

### 生产级安全与并发保障 / Production Guarantees
- **WAL 持久化与并发配置**：打开数据库时自动设置 `journal_mode=WAL`、`synchronous=NORMAL`、`foreign_keys=ON`、`busy_timeout=5000`，并以事务幂等初始化 `tasks` 表、复合索引及 `schema_version`。
- **零 SQL 拼接（防注入）**：所有 SQL 均为静态参数化模板，所有字符串通过 `SQLITE_TRANSIENT` 绑定，杜绝悬垂指针与 SQL 注入。
- **乐观锁并发控制（409 Conflict）**：`PATCH /api/v1/tasks/:id` 必须携带 `version`，使用 `WHERE id = ? AND version = ?` 原子递增版本号，并准确区分 `404 Not Found` 与 `409 Conflict`。
- **确定性资源释放**：全部 `SqliteDb`、`SqliteStmt`、`JsonBuilder`、`Bytes` 与 `TaskPage` 均由 `defer` / `Drop` 释放，异常提前返回自动 `ROLLBACK`。

---

## 编译与运行 / Build & Run

> 需要系统自带 `libsqlite3`（macOS SDK 与主流 Linux 发行版均内置或通过 `libsqlite3-dev` 提供）。  
> Note: `--link-lib=-lsqlite3` passes `-lsqlite3` directly to the linker. Standard `kova build` (default or `--release`) is recommended (`KOVA_ZERO_KIR=1` is not currently used for this multi-file package).

```bash
# 1. 开发构建 / Debug build (~1.5s)
kova build examples/web_sqlite_service --link-lib=-lsqlite3 -o ./web_sqlite_service

# 或发布优化构建 / Release build (~2.4s, ~420 KiB binary)
kova build examples/web_sqlite_service --release --link-lib=-lsqlite3 -o ./web_sqlite_service

# 2. 启动服务 / Run server
KOVA_HOST=127.0.0.1 KOVA_PORT=8080 KOVA_DB_PATH=./tasks.db ./web_sqlite_service
```

### 环境变量 / Environment Variables
- `KOVA_HOST`：监听地址，默认 `127.0.0.1`
- `KOVA_PORT`：监听端口（`1..65535`），默认 `8080`
- `KOVA_DB_PATH`：SQLite 数据库文件路径，默认 `tasks.db`

---

## HTTP API 速览与 `curl` 示例 / API Reference & `curl` Examples

所有 JSON 响应均返回 `Content-Type: application/json; charset=utf-8`，错误体统一为 `{"error":{"code":"...","message":"..."}}`。

### 1. 健康检查 / Health Check
```bash
curl -i http://127.0.0.1:8080/healthz
# 200 OK
# {"status":"ok","db":"ok"}
```

### 2. 创建任务 / Create Task (`POST /api/v1/tasks`)
- `title`：必填，去除首尾空白后 `1..=120` 字节
- `description`：可选，最多 `4096` 字节，默认 `""`
- `status`：可选，`todo | doing | done`，默认 `todo`
- `priority`：可选，`1..=5`，默认 `3`
- 请求体上限：`64 KiB`（超出返回 `413 Payload Too Large`）

```bash
curl -s -X POST http://127.0.0.1:8080/api/v1/tasks \
  -H 'Content-Type: application/json' \
  -d '{"title":"Ship Kova SQLite service","description":"WAL + optimistic locking","priority":5}'
# 201 Created
# {"id":1,"title":"Ship Kova SQLite service","description":"WAL + optimistic locking","status":"todo","priority":5,"version":1,"created_at":...,"updated_at":...}
```

### 3. 分页查询与状态筛选 / List & Filter Tasks (`GET /api/v1/tasks`)
- `status`：可选（`todo | doing | done`）
- `limit`：可选，自动钳制在 `1..=100`（默认 `20`）
- `offset`：可选，`>= 0`（默认 `0`）

```bash
curl -s 'http://127.0.0.1:8080/api/v1/tasks?status=todo&limit=20&offset=0'
# 200 OK
# {"items":[...],"total":1,"limit":20,"offset":0}
```

### 4. 查询单个任务 / Get Task (`GET /api/v1/tasks/:id`)
```bash
curl -s http://127.0.0.1:8080/api/v1/tasks/1
```

### 5. 乐观锁更新任务 / Optimistic-Lock Update (`PATCH /api/v1/tasks/:id`)
- 必须携带当前 `version`；版本过期返回 `409 Conflict`
- 状态流转规则：`todo` -> `doing | done`，`doing` -> `todo | done`，`done` -> `doing`（允许重新打开至进行中，不允许直接跳回 `todo`）

```bash
# 正确版本 -> 200 OK (version 1 -> 2)
curl -s -X PATCH http://127.0.0.1:8080/api/v1/tasks/1 \
  -H 'Content-Type: application/json' \
  -d '{"version":1,"status":"doing","priority":4}'

# 过期版本 -> 409 Conflict
curl -i -X PATCH http://127.0.0.1:8080/api/v1/tasks/1 \
  -H 'Content-Type: application/json' \
  -d '{"version":1,"title":"Stale update"}'
```

### 6. 统计汇总 / Task Statistics (`GET /api/v1/stats`)
```bash
curl -s http://127.0.0.1:8080/api/v1/stats
# 200 OK
# {"total":1,"todo":0,"doing":1,"done":0}
```

### 7. 删除任务 / Delete Task (`DELETE /api/v1/tasks/:id`)
```bash
curl -i -X DELETE http://127.0.0.1:8080/api/v1/tasks/1
# 204 No Content (再次删除返回 404 Not Found)
```

---

## 端到端自动化验证 / Automated E2E Verification

```bash
# 默认构建 + 27 项实时 HTTP/SQLite/SQL注入/重启持久化测试
python3 examples/web_sqlite_service/verify_e2e.py

# 使用自定义编译器路径或 --release 模式
KOVA_BIN=/path/to/kova python3 examples/web_sqlite_service/verify_e2e.py --release
```
