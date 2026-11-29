#include "keel/build/cache_storage.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/build/virtual_workspace.hpp"
#include "keel/build/wasm_chunks.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdlib>
#include <fstream>
#include <future>
#include <iostream>
#include <source_location>
#include <sstream>
#include <thread>

namespace {
namespace fs = std::filesystem;
using namespace keel::build;
using namespace std::chrono_literals;

void check(bool ok, std::string_view detail,
           const std::source_location where = std::source_location::current()) {
    if (!ok) throw std::runtime_error(std::to_string(where.line()) + ": " + std::string(detail));
}

void set_env(const char* name, const char* value) {
#ifdef _WIN32
    check(_putenv_s(name, value ? value : "") == 0, name);
#else
    check((value ? ::setenv(name, value, 1) : ::unsetenv(name)) == 0, name);
#endif
}

class Environment {
public:
    Environment(const char* name, const char* value) : name_(name) {
        if (const char* previous = std::getenv(name)) previous_ = previous;
        set_env(name, value);
    }
    Environment(const char* name, const fs::path& value) : Environment(name, value.string().c_str()) {}
    ~Environment() { set_env(name_, previous_ ? previous_->c_str() : nullptr); }
private:
    const char* name_;
    std::optional<std::string> previous_;
};

struct Temp {
    fs::path root = create_cache_scratch_directory(fs::current_path(), "cache-v2-test-");
    ~Temp() {
        std::error_code error;
#ifdef _WIN32
        for (fs::recursive_directory_iterator it(root, error), end; !error && it != end; it.increment(error)) {
            if (it->is_regular_file(error))
                fs::permissions(it->path(), fs::perms::owner_write, fs::perm_options::add, error);
        }
#endif
        fs::remove_all(root, error);
    }
};

void write(const fs::path& path, std::string_view bytes) {
    if (!path.parent_path().empty()) fs::create_directories(path.parent_path());
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    out.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
    out.close();
    check(bool(out), path.string());
}

std::string load(const fs::path& path) {
    const MappedCacheFile map(path);
    return std::string(map.bytes());
}

std::string shell_quote(std::string_view arg) {
#ifdef _WIN32
    return "\"" + std::string(arg) + "\"";
#else
    std::string result = "'";
    for (const char c : arg) {
        if (c == '\'') result += "'\\''";
        else result += c;
    }
    return result + "'";
#endif
}

struct Commands {
    fs::path folder;
    fs::path compiler;

    std::string run(const fs::path& exe, const std::vector<std::string>& args) const {
        const auto out = folder / ("output-" + cache_random_suffix());
        // An initial cd keeps cmd.exe from treating a quoted executable as
        // the outer quoted command on Windows.
#ifdef _WIN32
        std::string command = "cd /d ";
#else
        std::string command = "cd ";
#endif
        command += shell_quote(folder.string()) + " && " + shell_quote(exe.string());
        for (const auto& arg : args) command += " " + shell_quote(arg);
        command += " > " + shell_quote(out.string()) + " 2>&1";
        const auto status = std::system(command.c_str());
        const auto contents = load(out);
        fs::remove(out);
        check(status == 0, command + "\n" + contents);
        return contents;
    }

    std::string keel(std::initializer_list<std::string> args) const { return run(compiler, args); }
    void git(std::initializer_list<std::string> args) const { (void)run("git", args); }
};

std::string timing_json(std::string_view output) {
    std::istringstream lines{std::string(output)};
    for (std::string line; std::getline(lines, line);) {
        if (!line.starts_with('{')) continue;
        if (line.contains("\"cache_io\"")) return line;
    }
    throw std::runtime_error("missing cache timing record: " + std::string(output));
}

void test_zones(const Commands& cmd) {
    const auto project = cmd.folder / "project";
    const auto scratch = cmd.folder / "scratch";
    const auto hot = cmd.folder / "hot";
    const auto local = cmd.folder / "local";
    const auto archive = cmd.folder / "shared";
    const auto base = cmd.folder / "base";
    const Environment local_env("KEEL_LOCAL_CACHE_DIR", local);
    const Environment scratch_env("KEEL_SCRATCH_DIR", scratch);
    const Environment hot_env("KEEL_HOT_CACHE_DIR", hot);
    const Environment base_env("KEEL_BASE_CACHE_DIRS", base);
    const Environment cold_env("KEEL_SHARED_ARCHIVE_DIR", archive);
    const Environment profile_env("KEEL_IO_PROFILE", "hdd");
    const Environment frontend_env("KEEL_FRONTEND_CACHE", "1");
    const Environment cgu_env("KEEL_CGU_COUNT", "4");

    write(project / "keel.mod", ".{ name: \"project\" }\n");
    std::string source = "package project\nfn main() -> i64 { return value0() }\n";
    for (int i = 0; i < 32; ++i)
        source += "fn value" + std::to_string(i) + "() -> i64 { return 0 }\n";
    source += "test \"workspace smoke\" { assert_eq(value0(), 0) }\n";
    write(project / "src/main.keel", source);
    const auto zones = resolve_cache_zones(project);
    check(zones.profile == IoProfile::HddSequential && zones.workspace == project &&
          zones.scratch == scratch && zones.local_cache.parent_path().parent_path() == local &&
          zones.hot_exec == hot && zones.cold_shared == archive &&
          zones.read_only_base_dirs == std::vector{base}, "four-zone environment resolution");
    check(resolve_cache_zones(project / "other").local_cache != zones.local_cache,
          "workspace hashes isolate local state");

    const auto info_text = cmd.keel({"cache", "info", "--json", "--project", project.string(),
                                     "--io-profile", "network-low-io"});
    auto info = keel::sema::JsonReader(info_text).read();
    auto io = info.at("cache_io");
    check(io.at("io_profile").text() == "network-low-io", "CLI overrides environment profile");
    const auto json_zones = io.at("zones");
    check(json_zones.at("workspace").at("storage").text() == "virtual_ro_tree" &&
          json_zones.at("scratch").at("path").text() == scratch.generic_string() &&
          json_zones.at("hot_exec").at("storage").text() == "loose_mmap" &&
          json_zones.at("cold_shared").at("storage").text() == "stream_bundle" &&
          io.at("read_only_base_dirs").items().at(0).at("storage").text() == "immutable_pack",
          "cache info reports the selected physical formats");

    cmd.keel({"check", project.string(), "--io-profile", "network-low-io"});
    cmd.keel({"run", project.string(), "--io-profile=network-low-io"});
    cmd.keel({"test", project.string(), "--io-profile=network-low-io"});
    check(!fs::exists(project / ".keel-cache") && !fs::exists(project / "keel-out"),
          "check, run and test leave the workspace untouched");
    const auto output = project / "program";
    const auto build = [&] {
        return timing_json(cmd.keel({"build", project.string(), "-o", output.string(), "--timings",
                                "--format=json", "--io-profile=network-low-io"}));
    };
    const auto cold_json = build();
    const auto cold = keel::sema::JsonReader(cold_json).read();
    io = cold.at("cache_io");
    check(fs::is_regular_file(output) && !fs::exists(project / ".keel-cache"),
          "build delivers output and keeps frontend state off workspace");
#ifndef _WIN32
    check(fs::is_regular_file(zones.local_cache / "stat-index.v2"), "build persists the workspace stat index");
#endif
    check(io.at("io_profile").text() == "network-low-io" &&
          io.at("source_files_read").number<uint64_t>().value_or(0) > 0 &&
          io.at("stat_count").number<uint64_t>().value_or(0) > 0 &&
          io.at("cross_zone_sequential_bytes").number<uint64_t>().value_or(0) == fs::file_size(output),
          "build timings account for compiler reads and final delivery");
    for (const auto& file : fs::recursive_directory_iterator(hot))
        check(file.path().extension() != ".dwo", "network-low-io suppresses split DWARF");

    // A fresh hot tier reuses frontend data and CGUs from the sealed base.
    const auto pack = cmd.folder / "base.kpk";
    const auto hydrated_hot = cmd.folder / "fresh-hot";
    cmd.keel({"cache", "seal", pack.string(), "--project", project.string()});
    {
        const Environment base_pack("KEEL_BASE_CACHE_DIRS", pack);
        const Environment fresh_hot("KEEL_HOT_CACHE_DIR", hydrated_hot);
        const auto warm_json = build();
        const auto warm = keel::sema::JsonReader(warm_json).read();
        check(warm.at("frontend_whole_hits").number<uint64_t>().value_or(0) == 1 &&
              warm.at("cgu_hits").number<uint64_t>().value_or(0) == 4 &&
              warm.at("cgu_misses").number<uint64_t>().value_or(1) == 0,
              "real compiler loads frontend and CGU hits from KPK1");
    }

    fs::path relative_cgu;
    for (const auto& file : fs::recursive_directory_iterator(hydrated_hot / "cas")) {
        if (file.path().extension() == ".o" && file.path().filename().string().starts_with("cgu-")) {
            relative_cgu = file.path().lexically_relative(hydrated_hot);
            break;
        }
    }
    check(!relative_cgu.empty(), "the main build hydrated a CGU object");
    const auto cgu = hot / relative_cgu;
    const auto cgu_bytes = load(cgu);
    publish_cache_file(cgu, "truncated", false);
    const auto corrupt_pack = cmd.folder / "corrupt-cgu.kpk";
    cmd.keel({"cache", "seal", corrupt_pack.string(), "--project", project.string()});
    publish_cache_file(cgu, cgu_bytes, false);
    {
        const Environment base_pack("KEEL_BASE_CACHE_DIRS", corrupt_pack);
        const auto repair_hot = cmd.folder / "repair-hot";
        const Environment fresh_hot("KEEL_HOT_CACHE_DIR", repair_hot);
        const auto repaired_json = build();
        const auto repaired = keel::sema::JsonReader(repaired_json).read();
        check(repaired.at("cgu_hits").number<uint64_t>().value_or(0) == 3 &&
              repaired.at("cgu_misses").number<uint64_t>().value_or(0) == 1,
              "sealing a truncated CGU does not turn it into a hit on a fresh hot tier: " + repaired_json);
        const auto rebuilt = repair_hot / relative_cgu;
        const auto rebuilt_digests = read_cgu_cache_index(fs::path(rebuilt).concat(".digests"));
        const auto rebuilt_bytes = load(rebuilt);
        check(!rebuilt_digests.empty() && rebuilt_bytes != "truncated" &&
              rebuilt_digests.front() == blake3_hex(rebuilt_bytes),
              "the rebuilt object is backed by its verified digest");
    }

    cmd.keel({"cache", "push", "--workspace", "compiler", "--branch", "main", "--client", "writer"});
    {
        const Environment pulled_hot("KEEL_HOT_CACHE_DIR", cmd.folder / "pulled-hot");
        cmd.keel({"cache", "pull", "--workspace", "compiler", "--branch", "main"});
        const auto pulled_json = build();
        const auto pulled = keel::sema::JsonReader(pulled_json).read();
        check(pulled.at("frontend_whole_hits").number<uint64_t>().value_or(0) == 1 &&
              pulled.at("cgu_hits").number<uint64_t>().value_or(0) == 4 &&
              pulled.at("cgu_misses").number<uint64_t>().value_or(1) == 0,
              "pulled cache reuses frontend and CGU artifacts on the destination filesystem");
    }

    write(project / "zones.keel", "scratch = \"../config-scratch\"\nio_profile = overlay-sandbox\n");
    const Environment no_scratch("KEEL_SCRATCH_DIR", nullptr);
    const Environment no_profile("KEEL_IO_PROFILE", nullptr);
    const auto from_file = resolve_cache_zones(project);
    check(from_file.scratch == cmd.folder / "config-scratch" &&
          from_file.profile == IoProfile::OverlaySandbox, "zones.keel resolves project-relative paths");
}

void test_atomic_and_hash(const fs::path& root) {
    const Environment force("KEEL_TEST_FORCE_ENOLCK", "1");
    const auto lock_path = root / "locks" / "key.lock";
    SingleflightLock lock(lock_path);
    SingleflightLock moved(std::move(lock));
    check(!moved.owns_lock() && moved.degraded() && !fs::exists(lock_path), "ENOLCK degrades without a lock write");

    const auto target = root / "immutable";
    const std::string payload(512 * 1024, 'a');
    publish_cache_file(target, payload);
    const MappedCacheFile reader(target);
    const auto mtime = fs::last_write_time(target);
    std::vector<std::future<std::set<fs::path>>> workers;
    for (int worker = 0; worker < 8; ++worker) {
        workers.push_back(std::async(std::launch::async, [&] {
            std::set<fs::path> names;
            for (int round = 0; round < 4; ++round) {
                CacheTempFile temp(target);
                check(temp.path().extension() == ".tmp" &&
                      temp.path().stem().extension().string().size() == 33,
                      "temporary suffix is 128 bits");
                check(names.insert(temp.path()).second, "unique temp in worker");
                temp.write("replacement");
                check(!temp.commit(target, true), "existing immutable publication succeeds idempotently");
                check(load(target) == payload, "other writers cannot replace the mmap backing file");
            }
            return names;
        }));
    }
    std::set<fs::path> names;
    for (auto& worker : workers) {
        auto part = worker.get();
        names.merge(part);
        check(part.empty(), "no cross-thread temp collision");
    }
    check(reader.bytes() == payload && fs::last_write_time(target) == mtime &&
          (fs::status(target).permissions() & fs::perms::owner_write) == fs::perms::none,
          "first read-only CAS publication remains intact");
    for (const auto& name : names) check(!fs::exists(name), "owned temp cleaned up");

    const auto source = root / "sources/one.keel";
    write(source, "aaaa");
    const auto recent = fs::file_time_type::clock::now();
    fs::last_write_time(source, recent);
    auto index = WorkspaceHashIndex::for_local_cache(root / "index");
    std::string error;
    check(index.hash_file(source, error) == blake3_hex("aaaa"), error);
    write(source, "bbbb");
    fs::last_write_time(source, recent);
    check(index.hash_file(source, error) == blake3_hex("bbbb") && index.full_reads() == 2 && index.hits() == 0,
          "same stat within racy-clean window still verifies content");
    fs::last_write_time(source, recent - 10s);
    {
        const Environment torn("KEEL_TEST_FORCE_TORN_READ", "1");
        const auto before = index.stat_count();
        check(index.hash_file(source, error) == blake3_hex("bbbb") &&
              index.full_reads() == 4 && index.stat_count() == before + 4,
              "mismatched after-stat discards the first read and retries");
    }
    check(index.save(error), error);
    auto reopened = WorkspaceHashIndex::for_local_cache(root / "index");
    check(reopened.load(error), error);
#ifndef _WIN32
    std::this_thread::sleep_for(3100ms); // Let both mtime and ctime settle.
#endif
    for (int i = 0; i < 10; ++i)
        check(reopened.hash_file(source, error) == blake3_hex("bbbb"), error);
#ifdef _WIN32
    check(reopened.full_reads() == 10 && reopened.hits() == 0,
          "without change metadata, settled sources still get hashed");
#else
    check(reopened.full_reads() == 0 && reopened.hits() == 10 && reopened.stat_count() == 10,
          "settled sources hit the persistent stat index");
#endif
    const auto settled_mtime = fs::last_write_time(source);
    write(source, "cccc");
    fs::last_write_time(source, settled_mtime);
    check(fs::last_write_time(source) == settled_mtime && !reopened.lookup(source) &&
              reopened.hash_file(source, error) == blake3_hex("cccc"),
          "a same-size edit restoring a settled mtime invalidates the cached hash");

    const auto old_index_path = root / "index/stat-index.v1";
    write(old_index_path, "stat-index.v1\n");
    WorkspaceHashIndex old_index(old_index_path);
    check(reopened.index_path() != old_index_path && !old_index.load(error),
          "legacy rows without change metadata cannot populate the stat index");

    WorkspaceDirectoryIndex listing;
    check(listing.may_contain(source) && !listing.may_contain(source.parent_path() / "absent.keel"),
          "directory index provides positive and negative candidates");
    const auto alternate = source.parent_path() / "ONE.keel";
    check(listing.may_contain(alternate) == fs::is_regular_file(alternate),
          "case-mismatched candidates follow filesystem lookup");
    fs::remove(source);
    check(listing.may_contain(source) && !WorkspaceDirectoryIndex{}.may_contain(source),
          "exact hits reuse the directory snapshot");
}

void test_case_insensitive_import(const Commands& cmd) {
    const auto project = cmd.folder / "case-import";
    write(project / "keel.mod", ".{ name: \"app\" }\n");
    write(project / "src/main.keel", "package app\nimport helper.{value}\nfn main() -> i64 { return value() }\n");
    write(project / "src/Helper.keel", "package helper\npub fn value() -> i64 { return 0 }\n");
    if (fs::is_regular_file(project / "src/helper.keel"))
        cmd.keel({"check", project.string()});
}

void test_wasm_blob_repair(const fs::path& root) {
    const Environment no_base("KEEL_BASE_CACHE_DIRS", nullptr);
    ActionCache cache(root);
    WasmChunk chunk{};
    chunk.package.name = "example";
    chunk.key = blake3_hex("wasm repair");
    const std::string wasm("\0asm\1\0\0\0", 8);
    int compiles = 0;
    const auto compile = [&](const WasmChunk&, std::string& output, std::string&) {
        ++compiles;
        output = wasm;
        return true;
    };
    std::string digest, error, bytes;
    check(cache.run_wasm_chunk(chunk, compile, digest, error), error);
    const auto blob = GlobalCacheLayout(root).cas_path(digest);
    fs::permissions(blob, fs::perms::owner_write, fs::perm_options::add);
    write(blob, "short");
    check(cache.run_wasm_chunk(chunk, compile, digest, error) && compiles == 2, error);
    check(cache.read_blob(digest, bytes) && bytes == wasm, "rebuild repairs a truncated WASM CAS blob");

    fs::permissions(blob, fs::perms::owner_write, fs::perm_options::add);
    write(blob, "tampered");
    chunk.key = blake3_hex("another action with the same wasm");
    check(cache.run_wasm_chunk(chunk, compile, digest, error) && compiles == 3, error);
    check(cache.read_blob(digest, bytes) && bytes == wasm, "publication repairs same-size CAS corruption");
    check(cache.run_wasm_chunk(chunk, {}, digest, error), "repaired action is reusable: " + error);
}

void test_split_dwarf_base(const fs::path& root) {
    CacheZones zones;
    zones.workspace = root;
    zones.hot_exec = root / "hot";
    const fs::path relative = "cas/ab/cgu-unit.o";
    const auto object = zones.hot_exec / relative;
    const auto dwo = fs::path(object).concat(".dwo");
    const auto index = fs::path(object).concat(".digests");
    const auto orphan = root / "orphan.kpk";
    const auto incomplete = root / "incomplete.kpk";
    const auto corrupt = root / "corrupt.kpk";
    const auto valid = root / "valid.kpk";
    write(object, "object");
    write(dwo, "debug");
    seal_cache_pack(zones, orphan);
    fs::remove(dwo);
    write_cgu_cache_index(index, std::vector{blake3_hex("object"), blake3_hex("debug")});
    seal_cache_pack(zones, incomplete);
    check(!find_base_cgu(relative, true, {orphan, incomplete}), "split CGUs cannot span distinct packs");
    write(dwo, "stale");
    seal_cache_pack(zones, corrupt);
    check(!find_base_cgu(relative, true, {corrupt}), "a matching pack checksum cannot certify a corrupt DWO");
    write(dwo, "debug");
    seal_cache_pack(zones, valid);
    const auto base = find_base_cgu(relative, true, {corrupt, valid});
    check(base && base->object == "object" && base->dwo == "debug", "lookup skips a corrupt earlier pack");
}

void test_pack_and_virtual_tree(const Commands& cmd) {
    const auto repo = cmd.folder / "git-project";
    const auto worktree = cmd.folder / "git-worktree";
    const auto git_config = cmd.folder / "empty-gitconfig";
    write(git_config, "");
    const Environment git_global("GIT_CONFIG_GLOBAL", git_config);
    const Environment git_system("GIT_CONFIG_SYSTEM", git_config);
    const Environment git_count("GIT_CONFIG_COUNT", nullptr);
    const Environment git_parameters("GIT_CONFIG_PARAMETERS", nullptr);
    const std::string code = "package clean\nfn main() -> i64 { return 0 }\n";
    write(repo / "src/clean.keel", code);
    cmd.git({"-C", repo.string(), "init", "-q", "-b", "main"});
    cmd.git({"-C", repo.string(), "add", "."});
    cmd.git({"-C", repo.string(), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-qm", "fixture"});
    cmd.git({"-C", repo.string(), "update-index", "--index-version", "4"});
    cmd.git({"-C", repo.string(), "worktree", "add", "-q", "--detach", worktree.string(), "HEAD"});
#ifndef _WIN32
    std::this_thread::sleep_for(3300ms);
#endif
    const auto hot = cmd.folder / "pack-hot";
    auto zones = resolve_cache_zones(repo, IoProfile::LocalNvme, hot);
    write(hot / "cas/ab/unit.o", "object bytes");
    write(hot / "frontend-v1/bmeta/ab/unit.bmeta", "public metadata");
    write(hot / "frontend-v1/kir/ab/unit.kir", "KIR bytes");
    write(hot / "early/ab/key", "early bytes");
    write(hot / "ac/ab/key", "action bytes");
    const auto path = cmd.folder / "sealed.kpk";
    seal_cache_pack(zones, path);
    const MappedCacheFile file(path);
    check(file.bytes().starts_with("KPK1"), "pack magic");
    const CachePack pack(path);
    const auto object = pack.find("cas/ab/unit.o");
    check(object && *object == "object bytes" &&
          reinterpret_cast<uintptr_t>(object->data()) % 64 == 0 && pack.find("cas/ab/unit.o")->data() == object->data(),
          "pack returns stable, 64-byte aligned views directly into its mapping");
    check(pack.find("frontend-v1/bmeta/ab/unit.bmeta") == "public metadata" &&
          pack.find("frontend-v1/kir/ab/unit.kir") == "KIR bytes" &&
          pack.find("ac/ab/key") == "action bytes" && pack.find("early/ab/key") == "early bytes",
          "pack includes all artifact and record classes");
#ifndef _WIN32
    const auto ar = cmd.folder / "members.a";
    write(ar, pack.object_archive());
    check(cmd.run("ar", {"-t", ar.string()}).contains("unit.o"), "pack object region is a readable ar archive");
#endif
    check(pack.find("base-tree.manifest")->starts_with("keel.base-tree.v1\n"), "pack includes tree manifest");

    zones = resolve_cache_zones(worktree, IoProfile::LocalNvme);
    zones.read_only_base_dirs = {path};
    VirtualWorkspaceTree tree(zones);
    const auto source = worktree / "src/clean.keel";
    std::string error;
    check(tree.hash_file(source, error) == blake3_hex(code), error);
#ifndef _WIN32
    check(tree.index().full_reads() == 0 && tree.base_hits() == 1,
          "clean linked worktree uses Git OID mapping with zero source reads");
#endif
    write(source, "dirty");
    check(tree.hash_file(source, error) == blake3_hex("dirty") && tree.index().full_reads() >= 1,
          "dirty worktree verifies actual bytes");

    zones.overlay_upperdir = cmd.folder / "upper";
    write(zones.overlay_upperdir / "src/.wh.clean.keel", "");
    write(zones.overlay_upperdir / "opaque/.wh..wh..opq", "");
    const VirtualWorkspaceTree overlay(zones);
    check(overlay.is_tombstoned(source) && overlay.is_tombstoned(worktree / "opaque/lower.keel") &&
          !overlay.is_tombstoned(worktree / "src/other.keel"), "upperdir whiteouts and opaque directories");
    check(!fs::exists(worktree / ".keel-cache"), "virtual workspace reader requires no workspace writes");
}

void test_bundles(const Commands& cmd) {
    const Environment force("KEEL_TEST_FORCE_ENOLCK", "1");
    const auto archive = cmd.folder / "new-archive-parent" / "nested" / "bundle-archive";
    std::atomic<bool> done = false;
    auto collector = std::async(std::launch::async, [&] {
        while (!done.load()) {
            (void)gc_cache_bundles(archive, 0);
            std::this_thread::sleep_for(10ms);
        }
    });
    std::vector<std::future<void>> clients;
    for (int client = 0; client < 8; ++client) {
        clients.push_back(std::async(std::launch::async, [&, client] {
            const auto id = "client-" + std::to_string(client);
            CacheZones upload, download;
            upload.hot_exec = cmd.folder / ("upload-" + id);
            download.hot_exec = cmd.folder / ("download-" + id);
            upload.cold_shared = download.cold_shared = archive;
            const CacheRef ref{"workspace", "branch", id};
            for (int round = 0; round < 4; ++round) {
                const auto blob = id + ":" + std::to_string(round) + std::string(78'001, 'z');
                const auto digest = blake3_hex(blob);
                const auto target = GlobalCacheLayout(upload.hot_exec).cas_path(digest);
                publish_cache_file(target, blob);
                const std::string relative = "ac/ab/record";
                write(upload.hot_exec / relative, digest);
                const auto name = push_cache_bundle(upload, ref);
                check(name.size() == 101, "bundle generation named by digest and nonce");
                check(pull_cache_bundle(download, ref) > 0, "streamed bytes pulled");
                check(load(download.hot_exec / relative) == digest &&
                      load(GlobalCacheLayout(download.hot_exec).cas_path(digest)) == blob,
                      "parallel ref slots return complete records and objects");
            }
        }));
    }
    std::exception_ptr error;
    for (auto& client : clients) {
        try { client.get(); }
        catch (...) { if (!error) error = std::current_exception(); }
    }
    done.store(true);
    collector.get();
    if (error) std::rethrow_exception(error);
    check(std::distance(fs::directory_iterator(archive / "refs/workspace/branch"),
                        fs::directory_iterator()) == 8, "one durable ref per concurrent client");

    const auto cli_hot = cmd.folder / "cli-upload";
    const auto cli_pull = cmd.folder / "cli-download";
    write(cli_hot / "ac/ab/record", "round trip");
    const Environment cold("KEEL_SHARED_ARCHIVE_DIR", archive);
    const auto pushed = cmd.keel({"cache", "push", "--workspace", "cli", "--branch", "stable",
                                   "--client", "a", "--global-cache-dir", cli_hot.string()});
    cmd.keel({"cache", "pull", "--workspace", "cli", "--branch", "stable",
              "--global-cache-dir", cli_pull.string()});
    check(load(cli_pull / "ac/ab/record") == "round trip", "public push/pull round trip");
    cmd.keel({"cache", "gc", "--max-age", "0"});
    check(std::distance(fs::directory_iterator(archive / "bundles"), fs::directory_iterator()) == 9,
          "gc preserves all nine live bundles and removes old generations");
    auto name = pushed;
    while (!name.empty() && (name.back() == '\r' || name.back() == '\n')) name.pop_back();
    const auto file = archive / "bundles" / name;
    auto bytes = load(file);
    check(bytes.starts_with("KSB1") && bytes.size() > 65, "live bundle survives gc");
    bytes[bytes.size() - 66] ^= 1;
    fs::permissions(file, fs::perms::owner_write, fs::perm_options::add);
    write(file, bytes);

    CacheZones corrupt;
    corrupt.cold_shared = archive;
    corrupt.hot_exec = cmd.folder / "corrupt-pull";
    bool rejected = false;
    try { (void)pull_cache_bundle(corrupt, {"cli", "stable", "a"}); }
    catch (const std::exception&) { rejected = true; }
    check(rejected && !fs::exists(corrupt.hot_exec / "ac"), "corrupt input fails before installing records");
}
} // namespace

int main(int argc, char** argv) {
    try {
        check(argc == 2, "pass path to keelc");
        Temp temp;
        const Commands commands{fs::canonical(temp.root), fs::absolute(argv[1])};
        const Environment scratch("KEEL_SCRATCH_DIR", commands.folder / "test-scratch");
        test_zones(commands);
        test_atomic_and_hash(commands.folder / "atomic");
        test_case_insensitive_import(commands);
        test_wasm_blob_repair(commands.folder / "wasm-repair");
        test_split_dwarf_base(commands.folder / "split-dwarf");
        test_pack_and_virtual_tree(commands);
        test_bundles(commands);
        std::cout << "Cache storage v2 passed\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "Cache storage v2: " << error.what() << '\n';
        return 1;
    }
}
