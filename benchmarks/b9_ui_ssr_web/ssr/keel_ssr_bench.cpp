#include "keel/runtime/rt_types.h"
#include "keel/view_backend/html_emitter.hpp"
#include "keel/view_backend/kview_verifier.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <new>
#include <stdexcept>

namespace {

thread_local bool measuring = false;
thread_local size_t allocations = 0;

void* allocate(size_t size, size_t alignment = 0) {
    if (measuring) ++allocations;
    size = size ? size : 1;
    void* memory = alignment ? std::aligned_alloc(alignment, (size + alignment - 1) / alignment * alignment)
                             : std::malloc(size);
    if (!memory) throw std::bad_alloc();
    return memory;
}

} // namespace

void* operator new(size_t size) { return allocate(size); }
void* operator new[](size_t size) { return allocate(size); }
void* operator new(size_t size, std::align_val_t alignment) { return allocate(size, size_t(alignment)); }
void* operator new[](size_t size, std::align_val_t alignment) { return allocate(size, size_t(alignment)); }
void operator delete(void* memory) noexcept { std::free(memory); }
void operator delete[](void* memory) noexcept { std::free(memory); }
void operator delete(void* memory, size_t) noexcept { std::free(memory); }
void operator delete[](void* memory, size_t) noexcept { std::free(memory); }
void operator delete(void* memory, std::align_val_t) noexcept { std::free(memory); }
void operator delete[](void* memory, std::align_val_t) noexcept { std::free(memory); }
void operator delete(void* memory, size_t, std::align_val_t) noexcept { std::free(memory); }
void operator delete[](void* memory, size_t, std::align_val_t) noexcept { std::free(memory); }

namespace {

using namespace keel::view_backend;
using namespace std::string_view_literals;

constexpr uint32_t row_count = 1000;
constexpr auto payload = " <script>&\"'"sv;

struct Rows {
    uint32_t count = row_count;
    std::array<uint32_t, row_count> ids{};
    std::array<keel_str_t, row_count> labels{};

    Rows() {
        for (uint32_t i = 0; i < count; ++i) {
            ids[i] = 1001 + i;
            const auto label = std::to_string(ids[i]) + std::string(payload);
            std::copy(label.begin(), label.end(), labels[i].u.sso.buf);
            labels[i].u.sso.meta = static_cast<uint8_t>(label.size());
        }
    }
};

template<class T>
auto bytes(const T& value) { return std::as_bytes(std::span(&value, 1)); }

std::span<const std::byte> read_field(void* context, const FieldImport& field,
                                     const SsrRowScope* row) noexcept {
    const auto& rows = *static_cast<const Rows*>(context);
    if (field.field_id == 1) return bytes(rows.count);
    if (field.field_id == 2) return bytes(rows.ids.at(row->index));
    return bytes(rows.labels.at(row->index));
}

ExprInstruction field(uint32_t index) { return {ExprOp::ReadField, {}, index}; }

ViewHirUnit table_hir() {
    ViewHirUnit hir;
    hir.view_id = 1;
    hir.module = "bench.table";
    hir.fn_name = "table";
    hir.target_abi_id = target_abi_id(sizeof(void*));
    hir.field_imports = {{7, 1, CodecId::U32, 4, 0, 4}, {7, 2, CodecId::U32, 4, 4, 4},
                         {7, 3, CodecId::GermanString24, 8, 8, 24}};
    hir.state_layout_fingerprint = compute_state_layout_fingerprint(hir.target_abi_id, hir.field_imports);
    ViewNode table;
    table.structural_slot_id = 1;
    table.primitive = PrimitiveKind::Canvas;
    table.children = {{ChildKind::Each, 2, kNoIndex, 10, {field(0)}}};
    ViewNode row;
    row.structural_slot_id = 20;
    row.primitive = PrimitiveKind::Canvas;
    row.children = {{ChildKind::Node, 1}};
    ViewNode cell;
    cell.structural_slot_id = 21;
    cell.primitive = PrimitiveKind::Text;
    cell.rx_bindings = {{PropertyId::Text, property_schema(PropertyId::Text)->dirty_tier, {field(2)}}};
    hir.templates = {{1, {table}}, {2, {row, cell}}};
    return hir;
}

// ViewHIR has no table primitives. Map the fixture's static chunks at the
// sink, leaving runtime values, escaping and anchors to the Keel emitter.
bool table_sink(void* output, std::string_view chunk) noexcept {
    if (chunk == "<canvas><!--k:10-->"sv) chunk = "<table><tbody><!--k:10-->"sv;
    else if (chunk == "<!--/k:10--></canvas>"sv) chunk = "<!--/k:10--></tbody></table>"sv;
    else if (chunk == "<canvas><!--k:21--><span data-keel-node=\"21\" aria-label=\""sv)
        chunk = "<tr><!--k:21--><td data-keel-node=\"21\" aria-label=\""sv;
    else if (chunk == "<!--/k:21--></span><!--/k:21--></canvas>"sv)
        chunk = "<!--/k:21--></td><!--/k:21--></tr>"sv;
    return static_cast<SsrBuffer*>(output)->write(chunk);
}

void save(const char* path, std::string_view data) {
    std::ofstream output(path, std::ios::binary);
    output.write(data.data(), data.size());
    output.close();
    if (!output) throw std::runtime_error("could not save benchmark artifact");
}

} // namespace

int main(int argc, char** argv) {
    if (argc != 6) return 2;
    const std::string_view profile = argv[1];
    const bool keyed = profile == "keyed";
    if (!keyed && profile != "unkeyed") return 2;
    const auto iterations = std::stoul(argv[2]);
    const auto warmup = std::stoul(argv[3]);
    const auto hir = table_hir();
    const SsrEachKeyBinding key{{1, 10}, {field(1)}};
    const SsrAttributeBinding attribute{{2, 21}, SsrWebAttribute::AriaLabel, {field(2)}};
    const auto view = compile_view_hir_to_ssr(hir, {
        .web_attributes = std::span(&attribute, 1),
        .each_keys = keyed ? std::span(&key, 1) : std::span<const SsrEachKeyBinding>{},
    });
    Rows rows;
    std::vector<char> arena(512 * 1024);
    std::vector<char> scratch(96 * 1024);
    SsrBuffer output(arena);
    SsrBuffer stream(table_sink, &output);
    const SsrDataSource source{.context = &rows, .read_field = read_field, .scratch = scratch};
    const auto render = [&] {
        output.reset();
        stream.reset();
        if (render_ssr_stream(view, source, stream) != SsrRenderResult::Ok)
            throw std::runtime_error("Keel table render failed");
    };

    render();
    const ViewHostRegistry registry{.target_abi_id = hir.target_abi_id,
        .state_layout_fingerprint = hir.state_layout_fingerprint, .field_imports = hir.field_imports};
    const auto wire = encode_kview_module(hir, {.html = KviewHtml{{std::string(output.written())}, {}}});
    const auto verified = verify_kview_module(wire, registry, false);
    if (!verified || !verified.module->section(SectionTag::HTML))
        throw std::runtime_error("Keel table .kview verification failed: " + verified.diagnostic);
    save(argv[5], {reinterpret_cast<const char*>(wire.data()), wire.size()});

    for (size_t i = 0; i < warmup; ++i) render();
    using Clock = std::chrono::steady_clock;
    std::vector<int64_t> samples(iterations);
    measuring = true;
    for (auto& sample : samples) {
        const auto start = Clock::now();
        render();
        sample = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
    }
    measuring = false;
    save(argv[4], output.written());

    std::cout << "{\"heap_allocations\":" << allocations << ",\"samples_ns\":[";
    for (size_t i = 0; i < samples.size(); ++i) std::cout << (i ? "," : "") << samples[i];
    std::cout << "]}\n";
}
