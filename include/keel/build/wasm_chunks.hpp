#pragma once

#include "keel/build/global_cache.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/options.hpp"

#include <algorithm>
#include <array>
#include <map>
#include <ranges>
#include <set>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace keel::build {

enum class WasmChunkMode { Single, Layered };
enum class WasmLayer { L0, L0Std, L1, L2 };

inline constexpr std::array<std::string_view, 16> wasm_standard_packages{
    "std_core", "std.alloc", "std.mem", "std.bytes", "std.collections", "std.json",
    "std.err", "std.fmt", "std.iter", "std.encoding", "std.regex", "std.url",
    "std.text", "std.compress", "std.cache", "std.internal.opaque",
};
inline constexpr std::array<std::string_view, 3> wasm_runtime_packages{
    "keel_rt_core", "keel_rt_gc", "keel_rt_debug",
};

inline bool is_wasm_standard_package(std::string_view name) {
    return std::ranges::find(wasm_standard_packages, name) != wasm_standard_packages.end();
}

inline bool is_wasm_runtime_package(std::string_view name) {
    return std::ranges::find(wasm_runtime_packages, name) != wasm_runtime_packages.end();
}

inline bool is_wasm_base_package(std::string_view name) {
    return is_wasm_runtime_package(name) || is_wasm_standard_package(name);
}

struct WasmPackage {
    std::string name;
    std::string semantic_fingerprint;
    std::map<std::string, std::string> sources;  // Package-relative source identity -> bytes.
    std::vector<std::string> eager_imports;
    std::vector<std::string> lazy_imports;
};

struct WasmChunk {
    WasmPackage package;
    WasmLayer layer;
    std::string key;
    std::string logical_id;
    std::string url;
    std::vector<std::string> dependencies;  // Direct eager package names.
    std::vector<std::string> preload;       // Transitive eager logical IDs in dependency order.
    bool external = false;
    std::string integrity;

    [[nodiscard]] bool is_base() const { return layer == WasmLayer::L0 || layer == WasmLayer::L0Std; }
    [[nodiscard]] int optimization(int app_opt) const { return is_base() ? opt_min_size : app_opt; }
};

struct WasmStaticPackage {
    std::string logical_id;
    std::string semantic_fingerprint;
    std::string key;
    std::string url;
    std::string sha256;
    std::string integrity;
    std::vector<std::string> preload;
};

struct WasmStaticManifest {
    static constexpr std::string_view schema = "keel.wasm-static-manifest.v1";

    std::string target;
    std::string abi_fingerprint;
    std::string base_url;
    std::map<std::string, WasmStaticPackage> packages;

    [[nodiscard]] std::string json() const;
    [[nodiscard]] static WasmStaticManifest parse(std::string_view json);
    [[nodiscard]] static std::string sri(std::string_view sha256);
};

struct WasmChunkPlan {
    static constexpr std::string_view runtime = "keel_rt_core";
    static constexpr std::string_view std_core = "std_core";

    std::string entry;
    std::string target_abi_fingerprint;
    int opt_level;
    std::map<std::string, WasmChunk> chunks;
    std::vector<std::string> order;
    std::map<std::string, std::vector<std::string>> prefetch;

    void apply_static_manifest(const WasmStaticManifest& manifest, std::string_view target,
                               std::string_view base_url_override = {});

    [[nodiscard]] auto materialized_order() const {
        return order | std::views::filter([this](const std::string& name) { return !chunks.at(name).external; });
    }

    // The dependency order is part of the loader protocol. All requests can
    // start together, while imports must be instantiated before their callers.
    [[nodiscard]] std::string importmap_json() const {
        std::string json = "{\"entry\":";
        const auto quote = [&](std::string_view text) {
            json += '"';
            for (unsigned char byte : text) {
                if (byte < 0x20) {
                    constexpr std::string_view hex = "0123456789abcdef";
                    json += "\\u00";
                    json += hex[byte >> 4];
                    json += hex[byte & 0xf];
                } else {
                    if (byte == '"' || byte == '\\') json += '\\';
                    json += static_cast<char>(byte);
                }
            }
            json += '"';
        };
        quote(chunks.at(entry).logical_id);
        json += ",\"imports\":{";
        bool comma = false;
        for (const auto& [name, chunk] : chunks) {
            if (comma) json += ',';
            comma = true;
            quote(chunk.logical_id);
            json += ':';
            quote(chunk.url);
        }
        json += "},\"preload\":{";
        comma = false;
        for (const auto& [name, chunk] : chunks) {
            if (chunk.preload.empty()) continue;
            if (comma) json += ',';
            comma = true;
            quote(chunk.logical_id);
            json += ":[";
            for (size_t i = 0; i < chunk.preload.size(); ++i) {
                if (i) json += ',';
                quote(chunk.preload[i]);
            }
            json += ']';
        }
        json += '}';
        comma = false;
        for (const auto& [name, chunk] : chunks) {
            if (chunk.integrity.empty()) continue;
            json += comma ? "," : ",\"integrity\":{";
            comma = true;
            quote(chunk.logical_id);
            json += ':';
            quote(chunk.integrity);
        }
        if (comma) json += '}';
        if (!prefetch.empty()) {
            json += ",\"prefetch\":{";
            bool first = true;
            for (const auto& [route, ids] : prefetch) {
                if (!first) json += ',';
                first = false;
                quote(route);
                json += ":[";
                for (size_t i = 0; i < ids.size(); ++i) {
                    if (i) json += ',';
                    quote(ids[i]);
                }
                json += ']';
            }
            json += '}';
        }
        return json + "}\n";
    }
};

enum class WasmTypeVisibility { Standard, Public, Private };

struct WasmTypeOwner {
    std::string package;
    WasmTypeVisibility visibility;
};

enum class WasmMonoLinkage { Export, Extern, Internal };

struct WasmMonoHome {
    std::string package;
    bool internal = false;

    [[nodiscard]] WasmMonoLinkage linkage_from(std::string_view caller) const {
        if (caller != package) {
            if (internal) throw std::invalid_argument("private specialization cannot cross a chunk boundary");
            return WasmMonoLinkage::Extern;
        }
        return internal ? WasmMonoLinkage::Internal : WasmMonoLinkage::Export;
    }
};

class WasmChunkPlanner {
public:
    // The runtime is required. An empty entry plans a base pack with no application.
    [[nodiscard]] static WasmChunkPlan plan(std::string entry, std::string target_abi_fingerprint,
                                           int opt_level, std::vector<WasmPackage> packages) {
        if (!valid_fingerprint(target_abi_fingerprint) || !valid_opt_level(opt_level))
            throw std::invalid_argument("invalid WASM target ABI fingerprint or optimization level");
        WasmChunkPlan result{std::move(entry), std::move(target_abi_fingerprint), opt_level, {}, {}, {}};
        std::set<std::string> routes;
        for (auto& package : packages) {
            const auto name = package.name;
            if (!valid_package(name) || !valid_fingerprint(package.semantic_fingerprint) ||
                result.chunks.contains(name))
                throw std::invalid_argument("invalid or duplicate WASM package `" + name + "`");
            sort_unique(package.eager_imports);
            sort_unique(package.lazy_imports);
            routes.insert(package.lazy_imports.begin(), package.lazy_imports.end());
            result.chunks.emplace(name, WasmChunk{std::move(package), WasmLayer::L1, {}, {}, {}, {}, {}, false, {}});
        }
        if (!result.chunks.contains(WasmChunkPlan::runtime.data()) ||
            (!result.entry.empty() && (!result.chunks.contains(result.entry) ||
                !result.chunks.contains(WasmChunkPlan::std_core.data()))) ||
            is_wasm_base_package(result.entry) || routes.contains(result.entry) ||
            std::ranges::any_of(routes, is_wasm_base_package))
            throw std::invalid_argument("WASM chunk plan needs distinct entry, base and lazy route packages");
        for (auto& [name, chunk] : result.chunks) {
            if (is_wasm_runtime_package(name)) chunk.layer = WasmLayer::L0;
            else if (is_wasm_standard_package(name)) chunk.layer = WasmLayer::L0Std;
            else if (result.entry.empty()) throw std::invalid_argument("application package in WASM base plan");
            else if (name == result.entry || routes.contains(name)) chunk.layer = WasmLayer::L2;
            chunk.dependencies = chunk.package.eager_imports;
            if (name != WasmChunkPlan::runtime) {
                chunk.dependencies.emplace_back(chunk.layer == WasmLayer::L0 || name == WasmChunkPlan::std_core ?
                    WasmChunkPlan::runtime : WasmChunkPlan::std_core);
                sort_unique(chunk.dependencies);
            }
            chunk.logical_id = "keel:" + name + "@" + shortened(chunk.package.semantic_fingerprint);
        }

        std::set<std::string> visiting, done, urls;
        const auto visit = [&](auto&& self, const std::string& name) -> void {
            if (done.contains(name)) return;
            if (!visiting.insert(name).second)
                throw std::invalid_argument("cyclic eager WASM import at `" + name + "`");
            auto& chunk = result.chunks.at(name);
            std::set<std::string> seen;
            const auto preload = [&](const auto& id) {
                if (seen.insert(id).second) chunk.preload.push_back(id);
            };
            std::vector<std::string> direct;
            for (const auto& dep : chunk.dependencies) {
                const auto found = result.chunks.find(dep);
                if (found == result.chunks.end() || found->second.layer > chunk.layer ||
                    found->second.layer == WasmLayer::L2)
                    throw std::invalid_argument("invalid eager WASM import `" + name + "` -> `" + dep + "`");
                self(self, dep);
                const auto& dependency = found->second;
                for (const auto& id : dependency.preload) preload(id);
                preload(dependency.logical_id);
                direct.push_back(dependency.package.semantic_fingerprint);
            }
            for (const auto& dep : chunk.package.lazy_imports) {
                if (chunk.is_base() || !result.chunks.contains(dep))
                    throw std::invalid_argument("invalid lazy WASM import `" + name + "` -> `" + dep + "`");
                direct.push_back(result.chunks.at(dep).package.semantic_fingerprint);
            }
            chunk.key = chunk_key(result.target_abi_fingerprint,
                                  chunk.optimization(opt_level), chunk.package.sources,
                                  std::move(direct));
            auto stem = name;
            std::ranges::replace(stem, '.', '_');
            std::string_view url_key = chunk.key;
            if (name == result.entry) stem = "entry";
            else if (chunk.layer == WasmLayer::L2) stem = "chunk_" + stem;
            else if (name == WasmChunkPlan::runtime) url_key = result.target_abi_fingerprint;
            else if (name == WasmChunkPlan::std_core) url_key = chunk.package.semantic_fingerprint;
            chunk.url = stem + "." + shortened(url_key) + ".wasm";
            if (!urls.insert(chunk.url).second)
                throw std::invalid_argument("colliding WASM chunk URL `" + chunk.url + "`");
            visiting.erase(name);
            done.insert(name);
            result.order.push_back(name);
        };
        for (const auto layer : {WasmLayer::L0, WasmLayer::L0Std, WasmLayer::L1, WasmLayer::L2})
            for (const auto& [name, chunk] : result.chunks)
                if (chunk.layer == layer) visit(visit, name);
        return result;
    }

    [[nodiscard]] static std::string chunk_key(std::string_view target_abi_fingerprint, int opt_level,
        const std::map<std::string, std::string>& sources, std::vector<std::string> dependency_fingerprints) {
        std::string material;
        const auto append = [&](std::string_view field) {
            material += std::to_string(field.size()) + ':';
            material += field;
        };
        append("keel.wasm-chunk.v1");
        append(target_abi_fingerprint);
        append(std::to_string(opt_level));
        append(std::to_string(sources.size()));
        for (const auto& [path, contents] : sources) {
            append(path);
            append(contents);
        }
        sort_unique(dependency_fingerprints);
        for (const auto& fingerprint : dependency_fingerprints) append(fingerprint);
        return blake3_hex(material);
    }

    [[nodiscard]] static WasmMonoHome assign_mono_home(const WasmChunkPlan& plan, const std::string& definition,
        const std::vector<WasmTypeOwner>& types, const std::string& caller) {
        const auto& defining_chunk = plan.chunks.at(definition);
        const auto& caller_chunk = plan.chunks.at(caller);
        for (const auto& type : types) {
            if (type.visibility == WasmTypeVisibility::Private && plan.chunks.at(type.package).layer == WasmLayer::L2) {
                if (type.package != caller)
                    throw std::invalid_argument("specialization uses another leaf's private type");
            }
        }
        if (std::ranges::any_of(types, [&](const auto& type) {
                return type.visibility == WasmTypeVisibility::Private && type.package == caller &&
                    caller_chunk.layer == WasmLayer::L2;
            })) return {caller, true};
        if (std::ranges::all_of(types, [&](const auto& type) {
                return type.visibility == WasmTypeVisibility::Standard || type.package == definition;
            })) {
            const bool standard = definition == WasmChunkPlan::std_core || definition.starts_with("std.");
            return {standard && std::ranges::all_of(types, [](const auto& type) {
                        return type.visibility == WasmTypeVisibility::Standard;
                    }) ? std::string(WasmChunkPlan::std_core) : definition};
        }

        const auto sees = [](const WasmChunk& from, const WasmChunk& owner) {
            return from.logical_id == owner.logical_id ||
                std::ranges::find(from.preload, owner.logical_id) != from.preload.end();
        };
        for (const auto& type : types) {
            if (type.visibility != WasmTypeVisibility::Public) continue;
            const auto& owner = plan.chunks.at(type.package);
            if (owner.layer == WasmLayer::L1 && sees(owner, defining_chunk) &&
                std::ranges::all_of(types, [&](const auto& arg) {
                    return arg.visibility == WasmTypeVisibility::Standard || sees(owner, plan.chunks.at(arg.package));
                })) return {type.package};
        }
        // Sibling owners may have no common type owner that sees the complete
        // instantiation. It can still be used privately where all types are visible.
        if (caller_chunk.layer == WasmLayer::L2 && sees(caller_chunk, defining_chunk) &&
            std::ranges::all_of(types, [&](const auto& type) {
                return type.visibility == WasmTypeVisibility::Standard || sees(caller_chunk, plan.chunks.at(type.package));
            })) return {caller, true};
        throw std::invalid_argument("no WASM chunk can own the specialization");
    }

private:
    static bool valid_package(std::string_view name) {
        return !name.empty() && name.front() != '.' && name.back() != '.' &&
            name.find("..") == std::string_view::npos &&
            std::ranges::all_of(name, [](char c) {
                return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                    (c >= '0' && c <= '9') || c == '.' || c == '_';
            });
    }
    static bool valid_fingerprint(std::string_view fingerprint) {
        return fingerprint.size() >= 16 && std::ranges::all_of(fingerprint, [](char c) {
            return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
        });
    }
    static std::string shortened(std::string_view fingerprint) { return std::string(fingerprint.substr(0, 16)); }
    static void sort_unique(std::vector<std::string>& values) {
        std::ranges::sort(values);
        values.erase(std::unique(values.begin(), values.end()), values.end());
    }
};


class GlobalCacheLayout;
[[nodiscard]] std::string cached_wasm_chunk(const GlobalCacheLayout& layout, const WasmChunk& chunk,
                                            const WasmChunkCompiler& compile, bool& hit);

}  // namespace keel::build
