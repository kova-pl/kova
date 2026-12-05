#pragma once

#include <cstdint>
#include <cstring>
#include <span>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace keel::compile_v2 {

enum class WasmValType : uint8_t {
    I32 = 0x7F,
    I64 = 0x7E,
    F32 = 0x7D,
    F64 = 0x7C,
    FuncRef = 0x70,
    VoidBlock = 0x40,
};

enum class WasmSectionId : uint8_t {
    Custom = 0,
    Type = 1,
    Import = 2,
    Function = 3,
    Table = 4,
    Memory = 5,
    Global = 6,
    Export = 7,
    Start = 8,
    Element = 9,
    Code = 10,
    Data = 11,
};

struct WasmFuncType {
    std::vector<WasmValType> params;
    std::vector<WasmValType> results;

    bool operator==(const WasmFuncType& o) const noexcept {
        return params == o.params && results == o.results;
    }
};

struct WasmLocalGroup {
    uint32_t count = 0;
    WasmValType type = WasmValType::I32;
};

class WasmByteBuffer {
public:
    void reserve(size_t n) { bytes_.reserve(n); }

    void push_u8(uint8_t b) { bytes_.push_back(b); }

    void push_bytes(std::span<const uint8_t> data) {
        bytes_.insert(bytes_.end(), data.begin(), data.end());
    }

    void push_uleb128(uint64_t val) {
        do {
            uint8_t byte = static_cast<uint8_t>(val & 0x7FU);
            val >>= 7U;
            if (val != 0) {
                byte |= 0x80U;
            }
            bytes_.push_back(byte);
        } while (val != 0);
    }

    void push_sleb128(int64_t val) {
        bool more = true;
        while (more) {
            uint8_t byte = static_cast<uint8_t>(val & 0x7F);
            val >>= 7;
            const bool sign_bit = (byte & 0x40U) != 0;
            if ((val == 0 && !sign_bit) || (val == -1 && sign_bit)) {
                more = false;
            } else {
                byte |= 0x80U;
            }
            bytes_.push_back(byte);
        }
    }

    void push_name(std::string_view s) {
        push_uleb128(s.size());
        bytes_.insert(bytes_.end(),
                      reinterpret_cast<const uint8_t*>(s.data()),
                      reinterpret_cast<const uint8_t*>(s.data()) + s.size());
    }

    [[nodiscard]] const std::vector<uint8_t>& bytes() const noexcept { return bytes_; }
    [[nodiscard]] std::vector<uint8_t> take() noexcept { return std::move(bytes_); }
    [[nodiscard]] size_t size() const noexcept { return bytes_.size(); }

private:
    std::vector<uint8_t> bytes_;
};

class WasmCodeBuilder {
public:
    void local_get(uint32_t idx) { buf_.push_u8(0x20); buf_.push_uleb128(idx); }
    void local_set(uint32_t idx) { buf_.push_u8(0x21); buf_.push_uleb128(idx); }
    void local_tee(uint32_t idx) { buf_.push_u8(0x22); buf_.push_uleb128(idx); }

    void i32_const(int32_t v) { buf_.push_u8(0x41); buf_.push_sleb128(v); }
    void i64_const(int64_t v) { buf_.push_u8(0x42); buf_.push_sleb128(v); }

    void i32_load(uint32_t align_log2 = 2, uint32_t offset = 0) {
        buf_.push_u8(0x28);
        buf_.push_uleb128(align_log2);
        buf_.push_uleb128(offset);
    }

    void i32_store(uint32_t align_log2 = 2, uint32_t offset = 0) {
        buf_.push_u8(0x36);
        buf_.push_uleb128(align_log2);
        buf_.push_uleb128(offset);
    }

    void i32_eqz() { buf_.push_u8(0x45); }
    void i32_eq() { buf_.push_u8(0x46); }
    void i32_lt_s() { buf_.push_u8(0x48); }
    void i32_ge_s() { buf_.push_u8(0x4E); }
    void i32_add() { buf_.push_u8(0x6A); }
    void i32_sub() { buf_.push_u8(0x6B); }
    void i32_mul() { buf_.push_u8(0x6C); }
    void i32_and() { buf_.push_u8(0x71); }
    void i32_xor() { buf_.push_u8(0x73); }
    void i32_shl() { buf_.push_u8(0x74); }
    void i32_shr_u() { buf_.push_u8(0x76); }

    void block_void() { buf_.push_u8(0x02); buf_.push_u8(static_cast<uint8_t>(WasmValType::VoidBlock)); }
    void loop_void() { buf_.push_u8(0x03); buf_.push_u8(static_cast<uint8_t>(WasmValType::VoidBlock)); }
    void br(uint32_t depth) { buf_.push_u8(0x0C); buf_.push_uleb128(depth); }
    void br_if(uint32_t depth) { buf_.push_u8(0x0D); buf_.push_uleb128(depth); }
    void ret() { buf_.push_u8(0x0F); }
    void end() { buf_.push_u8(0x0B); }

    void call(uint32_t func_idx) {
        buf_.push_u8(0x10);
        buf_.push_uleb128(func_idx);
    }

    void call_indirect(uint32_t type_idx, uint32_t table_idx = 0) {
        buf_.push_u8(0x11);
        buf_.push_uleb128(type_idx);
        buf_.push_uleb128(table_idx);
    }

    [[nodiscard]] const std::vector<uint8_t>& finish() {
        if (!ended_) {
            buf_.push_u8(0x0B);
            ended_ = true;
        }
        return buf_.bytes();
    }

private:
    WasmByteBuffer buf_;
    bool ended_ = false;
};

struct WasmFuncSpec {
    std::string export_name;
    WasmFuncType sig;
    std::vector<WasmLocalGroup> locals;
    std::vector<uint8_t> body_opcodes;
    bool register_in_table = false;
    uint32_t table_slot = 0;
};

struct WasmLayeredConfig {
    bool import_shared_env = true;
    uint32_t min_memory_pages = 2;
    uint32_t min_table_slots = 64;
};

class Wasm32DirectEmitter {
public:
    static std::vector<uint8_t> emit_module(
        std::span<const WasmFuncSpec> funcs,
        std::span<const WasmFuncType> extra_types = {},
        const WasmLayeredConfig& cfg = {}) {
        std::vector<WasmFuncType> types;
        types.reserve(extra_types.size() + funcs.size());
        for (const auto& t : extra_types) {
            intern_type(types, t);
        }
        std::vector<uint32_t> fn_type_indices;
        fn_type_indices.reserve(funcs.size());
        for (const auto& fn : funcs) {
            fn_type_indices.push_back(intern_type(types, fn.sig));
        }

        WasmByteBuffer out;
        out.reserve(256 + funcs.size() * 64);
        // WebAssembly binary magic + version 1
        const uint8_t header[8] = {0x00, 0x61, 0x73, 0x6D, 0x01, 0x00, 0x00, 0x00};
        out.push_bytes(header);

        // 1. Type Section
        if (!types.empty()) {
            WasmByteBuffer sec;
            sec.push_uleb128(types.size());
            for (const auto& t : types) {
                sec.push_u8(0x60);
                sec.push_uleb128(t.params.size());
                for (auto p : t.params) sec.push_u8(static_cast<uint8_t>(p));
                sec.push_uleb128(t.results.size());
                for (auto r : t.results) sec.push_u8(static_cast<uint8_t>(r));
            }
            emit_section(out, WasmSectionId::Type, sec);
        }

        // 2. Import Section (shared linear memory + indirect funcref table for zero-reset hot-swap)
        if (cfg.import_shared_env) {
            WasmByteBuffer sec;
            sec.push_uleb128(2);
            // env.memory
            sec.push_name("env");
            sec.push_name("memory");
            sec.push_u8(0x02);
            sec.push_u8(0x00);
            sec.push_uleb128(cfg.min_memory_pages);
            // env.__indirect_function_table
            sec.push_name("env");
            sec.push_name("__indirect_function_table");
            sec.push_u8(0x01);
            sec.push_u8(static_cast<uint8_t>(WasmValType::FuncRef));
            sec.push_u8(0x00);
            sec.push_uleb128(cfg.min_table_slots);
            emit_section(out, WasmSectionId::Import, sec);
        }

        // 3. Function Section
        if (!funcs.empty()) {
            WasmByteBuffer sec;
            sec.push_uleb128(funcs.size());
            for (uint32_t tidx : fn_type_indices) {
                sec.push_uleb128(tidx);
            }
            emit_section(out, WasmSectionId::Function, sec);
        }

        // 4/5. Local Table & Memory Sections when standalone
        if (!cfg.import_shared_env) {
            {
                WasmByteBuffer sec;
                sec.push_uleb128(1);
                sec.push_u8(static_cast<uint8_t>(WasmValType::FuncRef));
                sec.push_u8(0x00);
                sec.push_uleb128(cfg.min_table_slots);
                emit_section(out, WasmSectionId::Table, sec);
            }
            {
                WasmByteBuffer sec;
                sec.push_uleb128(1);
                sec.push_u8(0x00);
                sec.push_uleb128(cfg.min_memory_pages);
                emit_section(out, WasmSectionId::Memory, sec);
            }
        }

        // 7. Export Section
        uint32_t export_count = 0;
        for (const auto& fn : funcs) {
            if (!fn.export_name.empty()) ++export_count;
        }
        if (!cfg.import_shared_env) export_count += 2;
        if (export_count > 0) {
            WasmByteBuffer sec;
            sec.push_uleb128(export_count);
            if (!cfg.import_shared_env) {
                sec.push_name("memory");
                sec.push_u8(0x02);
                sec.push_uleb128(0);
                sec.push_name("__indirect_function_table");
                sec.push_u8(0x01);
                sec.push_uleb128(0);
            }
            for (size_t i = 0; i < funcs.size(); ++i) {
                if (!funcs[i].export_name.empty()) {
                    sec.push_name(funcs[i].export_name);
                    sec.push_u8(0x00);
                    sec.push_uleb128(i);
                }
            }
            emit_section(out, WasmSectionId::Export, sec);
        }

        // 9. Element Section (populate or hot-patch funcref slots in shared table 0)
        std::vector<std::pair<uint32_t, uint32_t>> elem_entries;
        for (size_t i = 0; i < funcs.size(); ++i) {
            if (funcs[i].register_in_table) {
                elem_entries.emplace_back(funcs[i].table_slot, static_cast<uint32_t>(i));
            }
        }
        if (!elem_entries.empty()) {
            WasmByteBuffer sec;
            sec.push_uleb128(elem_entries.size());
            for (const auto& [slot, fidx] : elem_entries) {
                sec.push_u8(0x00);  // active segment on table 0
                sec.push_u8(0x41);  // i32.const slot
                sec.push_sleb128(static_cast<int32_t>(slot));
                sec.push_u8(0x0B);  // end
                sec.push_uleb128(1);
                sec.push_uleb128(fidx);
            }
            emit_section(out, WasmSectionId::Element, sec);
        }

        // 10. Code Section
        if (!funcs.empty()) {
            WasmByteBuffer sec;
            sec.push_uleb128(funcs.size());
            for (const auto& fn : funcs) {
                WasmByteBuffer body;
                body.push_uleb128(fn.locals.size());
                for (const auto& lg : fn.locals) {
                    body.push_uleb128(lg.count);
                    body.push_u8(static_cast<uint8_t>(lg.type));
                }
                body.push_bytes(fn.body_opcodes);
                if (fn.body_opcodes.empty() || fn.body_opcodes.back() != 0x0B) {
                    body.push_u8(0x0B);
                }
                sec.push_uleb128(body.size());
                sec.push_bytes(body.bytes());
            }
            emit_section(out, WasmSectionId::Code, sec);
        }

        return out.take();
    }

    static std::vector<uint8_t> emit_hotswap_patch_chunk(
        uint32_t target_slot,
        WasmFuncSpec patched_fn,
        uint32_t min_memory_pages = 2,
        uint32_t min_table_slots = 64) {
        patched_fn.register_in_table = true;
        patched_fn.table_slot = target_slot;
        WasmLayeredConfig cfg{};
        cfg.import_shared_env = true;
        cfg.min_memory_pages = min_memory_pages;
        cfg.min_table_slots = min_table_slots;
        const WasmFuncSpec single[1] = {std::move(patched_fn)};
        return emit_module(single, {}, cfg);
    }

private:
    static uint32_t intern_type(std::vector<WasmFuncType>& types, const WasmFuncType& t) {
        for (size_t i = 0; i < types.size(); ++i) {
            if (types[i] == t) return static_cast<uint32_t>(i);
        }
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1);
    }

    static void emit_section(WasmByteBuffer& out, WasmSectionId id, const WasmByteBuffer& payload) {
        out.push_u8(static_cast<uint8_t>(id));
        out.push_uleb128(payload.size());
        out.push_bytes(payload.bytes());
    }
};

}  // namespace keel::compile_v2
