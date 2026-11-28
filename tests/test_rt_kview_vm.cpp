#include "keel/runtime/rt_kview_vm.h"
#include "keel/runtime/rt_types.h"
#include "keel/view_backend/kview_verifier.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <stdexcept>

#ifndef __has_feature
#define __has_feature(feature) 0
#endif
#if !defined(_WIN32) && (__has_feature(address_sanitizer) || defined(__SANITIZE_ADDRESS__))
#define KVIEW_ASAN_HEAP_HOOKS 1
#include <atomic>
#if __has_include(<sanitizer/allocator_interface.h>)
#include <sanitizer/allocator_interface.h>
#else
// GCC's libasan exports this hook even when its development headers omit it.
extern "C" int __sanitizer_install_malloc_and_free_hooks(
    void (*)(const volatile void*, size_t), void (*)(const volatile void*));
#define SANITIZER_CDECL
#endif
#endif

namespace {

using namespace keel::view_backend;
using enum CodecId;
using enum DirtyTier;
using enum ExprOp;
using enum PrimitiveKind;

constexpr uint64_t owner_id = 411;
using Bytes = std::vector<uint8_t>;
using Arena = std::array<std::byte, 32768>;

#if defined(KVIEW_ASAN_HEAP_HOOKS)
static_assert(std::atomic<bool>::is_always_lock_free && std::atomic<size_t>::is_always_lock_free);
std::atomic<bool> watch_heap{false};
std::atomic<size_t> heap_calls{0};

void SANITIZER_CDECL allocation(const volatile void* ptr, size_t) {
    if (ptr && watch_heap.load(std::memory_order_relaxed))
        heap_calls.fetch_add(1, std::memory_order_relaxed);
}

void SANITIZER_CDECL deallocation(const volatile void*) {}
#endif

void check(bool ok, const char* message) {
    if (!ok) throw std::runtime_error(message);
}

struct Verification {
    ViewHostRegistry registry;
    unsigned calls = 0;
    bool sandbox = false;
    const uint8_t* bytes = nullptr;
    size_t size = 0;
    std::string diagnostic;
};

bool verify(void* context, const uint8_t* bytes, size_t size, bool sandbox) {
    auto& verification = *static_cast<Verification*>(context);
    ++verification.calls;
    verification.sandbox = sandbox;
    verification.bytes = bytes;
    verification.size = size;
    auto result = verify_kview_module({bytes, size}, verification.registry, sandbox);
    verification.diagnostic = std::move(result.diagnostic);
    return bool(result);
}

ViewHirUnit unit(std::vector<FieldImport> fields = {}) {
    ViewHirUnit hir;
    hir.target_abi_id = target_abi_id(sizeof(void*));
    hir.state_layout_fingerprint = compute_state_layout_fingerprint(hir.target_abi_id, fields);
    hir.field_imports = std::move(fields);
    return hir;
}

Verification verifier_for(const ViewHirUnit& hir) {
    Verification verification;
    verification.registry.target_abi_id = hir.target_abi_id;
    verification.registry.state_layout_fingerprint = hir.state_layout_fingerprint;
    verification.registry.field_imports = hir.field_imports;
    verification.registry.child_imports = hir.child_imports;
    return verification;
}

KeelKviewModule native_module(const Bytes& bytes, Verification& verification) {
    KeelKviewModule module{};
    const auto status = keel_kview_prepare_native(&module, bytes.data(), bytes.size(),
                                                 verify, &verification);
    if (status != KEEL_KVIEW_OK)
        throw std::runtime_error("Native module rejected: " + verification.diagnostic);
    check(!verification.sandbox, "native verifier receives native mode");
    return module;
}

ViewNode node(uint32_t slot, PrimitiveKind kind) {
    ViewNode result;
    result.structural_slot_id = slot;
    result.primitive = kind;
    return result;
}

PropertyWrite text_prop(std::string text) {
    return {PropertyId::Text, DIRTY_LAYOUT, {GermanString24, 0, std::move(text)}};
}

ViewNode text_node(uint32_t slot, const char* text) {
    auto result = node(slot, Text);
    result.props.push_back(text_prop(text));
    return result;
}

ExprInstruction scalar(CodecId codec, uint64_t bits) {
    return {Literal, {codec, bits, {}}, 0};
}

ExprInstruction string(std::string text) {
    return {Literal, {GermanString24, 0, std::move(text)}, 0};
}

ExprInstruction expr(ExprOp opcode, uint32_t import_idx = 0) {
    return {opcode, {}, import_idx};
}

ReactiveBinding as_text(std::vector<ExprInstruction> expression) {
    return {PropertyId::Text, DIRTY_LAYOUT, std::move(expression)};
}

std::span<const KeelKviewOp> ops(const KeelKviewFrame& frame) {
    return {frame.ops, frame.op_count};
}

std::vector<std::string_view> text_ops(const KeelKviewFrame& frame) {
    std::vector<std::string_view> text;
    for (const auto& op : ops(frame)) {
        if (op.kind == KEEL_KVIEW_SET_TEXT)
            text.emplace_back(op.data.value.text.data, op.data.value.text.length);
    }
    return text;
}

const KeelKviewOp& prop(const KeelKviewFrame& frame, PropertyId id) {
    const auto it = std::ranges::find_if(ops(frame), [id](const KeelKviewOp& op) {
        return op.kind == KEEL_KVIEW_SET_PROP && op.property_id == static_cast<uint16_t>(id);
    });
    check(it != ops(frame).end(), "expected scalar property");
    return *it;
}

FieldImport field(uint32_t id, CodecId codec, size_t align, size_t offset, size_t width) {
    return {owner_id, id, codec, static_cast<uint16_t>(align), static_cast<uint32_t>(offset),
            static_cast<uint32_t>(width)};
}

uint64_t f32(float value) { return std::bit_cast<uint32_t>(value); }
uint64_t f64(double value) { return std::bit_cast<uint64_t>(value); }

void test_native_fields() {
    struct Owner {
        int64_t counter = -9007199254740993;
        bool draggable = true;
        keel_str_t short_text{};
        keel_str_t long_text{};
        int32_t signed32 = -28;
        uint32_t count = 4;
        uint64_t unsigned64 = UINT64_MAX - 1;
        float width = 1.75f;
        double height = 5.0;
        uint32_t backdrop = 7;
        uint64_t signal = 0xa123456789abcdef;
    } owner;
    static_assert(sizeof(keel_str_t) == 24);
    constexpr std::string_view short_text = "exactly 23 inline bytes";
    constexpr std::string_view long_text = "a longer string that is individually heap allocated";
    static_assert(short_text.size() == KEEL_STR_INLINE_CAP && long_text.size() > KEEL_STR_INLINE_CAP);
    std::memcpy(owner.short_text.u.sso.buf, short_text.data(), short_text.size());
    owner.short_text.u.sso.meta = static_cast<uint8_t>(short_text.size());
#if defined(KVIEW_ASAN_HEAP_HOOKS)
    watch_heap.store(true, std::memory_order_relaxed);
#endif
    std::unique_ptr<char, decltype(&std::free)> backing(
        static_cast<char*>(std::malloc(long_text.size())), std::free);
#if defined(KVIEW_ASAN_HEAP_HOOKS)
    watch_heap.store(false, std::memory_order_relaxed);
    check(heap_calls.load(std::memory_order_relaxed) > 0, "ASan hook observes heap allocation");
#endif
    check(bool(backing), "allocate long String backing");
    std::memcpy(backing.get(), long_text.data(), long_text.size());
    owner.long_text.u.view.ptr = reinterpret_cast<const uint8_t*>(backing.get());
    owner.long_text.u.view.len = static_cast<uint32_t>(long_text.size());
    owner.long_text.u.view.meta = KEEL_STR_TAG_ISLAND;

    auto hir = unit({
        field(1, I64, alignof(int64_t), offsetof(Owner, counter), sizeof(owner.counter)),
        field(2, Bool, alignof(bool), offsetof(Owner, draggable), sizeof(owner.draggable)),
        field(3, GermanString24, alignof(keel_str_t), offsetof(Owner, short_text), sizeof(keel_str_t)),
        field(4, GermanString24, alignof(keel_str_t), offsetof(Owner, long_text), sizeof(keel_str_t)),
        field(5, I32, alignof(int32_t), offsetof(Owner, signed32), sizeof(owner.signed32)),
        field(6, U32, alignof(uint32_t), offsetof(Owner, count), sizeof(owner.count)),
        field(7, U64, alignof(uint64_t), offsetof(Owner, unsigned64), sizeof(owner.unsigned64)),
        field(8, F32, alignof(float), offsetof(Owner, width), sizeof(owner.width)),
        field(9, F64, alignof(double), offsetof(Owner, height), sizeof(owner.height)),
        field(10, EnumTag32, alignof(uint32_t), offsetof(Owner, backdrop), sizeof(owner.backdrop)),
        field(11, SignalHandle8, alignof(uint64_t), offsetof(Owner, signal), sizeof(owner.signal)),
    });
    auto root = node(1, View);
    root.dirty_tier = DIRTY_TREE;
    root.boundary_flags = BOUNDARY_RELAYOUT_RIGID | BOUNDARY_REPAINT_LAYER;
    root.style_idx = 1;
    hir.style_constants = {{}, {{{PropertyId::Bg, DIRTY_PAINT, {U32, 0x123456ff, {}}},
                                 text_prop("style")}}};
    root.props = {text_prop("literal")};
    root.platform_bags = {{PLATFORM_SIM, {text_prop("sim")}},
                          {PLATFORM_WEB, {text_prop("web")}}};
    root.rx_bindings = {
        as_text({expr(ReadField, 0), expr(ToString), string(" count"), expr(Concat)}),
        {PropertyId::WindowDrag, DIRTY_LAYOUT, {expr(ReadField, 1)}},
        as_text({expr(ReadField, 2)}),
        as_text({expr(ReadField, 3)}),
        as_text({expr(ReadField, 4), scalar(I32, 2), expr(Divide),
                 scalar(I32, 3), expr(Subtract), expr(ToString)}),
        {PropertyId::Items, DIRTY_TREE, {expr(ReadField, 5), scalar(U32, 2), expr(Multiply)}},
        as_text({expr(ReadField, 6), scalar(U64, 1), expr(Add), expr(ToString)}),
        {PropertyId::Width, DIRTY_LAYOUT, {expr(ReadField, 7), scalar(F32, f32(0.5f)), expr(Add)}},
        as_text({expr(ReadField, 8), scalar(F64, f64(2.0)), expr(Divide), expr(ToString)}),
        {PropertyId::Backdrop, DIRTY_PAINT, {expr(ReadField, 9)}},
        {PropertyId::Height, DIRTY_LAYOUT, {expr(ReadSignal, 10)}},
        {PropertyId::WhenBranch, DIRTY_TREE, {expr(ReadField, 2), string(std::string(short_text)), expr(Equal)}},
    };
    hir.templates = {{502, {std::move(root), node(2, Text), node(3, Image), node(4, Scroll),
                            node(5, VirtualList), node(6, Input), node(7, Canvas), node(8, Overlay)}}};
    KviewEncodeOptions encode_options;
    encode_options.html = KviewHtml{{"ssr"}, {".abc{}"}};
    encode_options.include_source_map = true;
    hir.templates[0].nodes[0].source_span = {"view.keel", 2, 7, 2, 20};
    const auto bytes = encode_kview_module(hir, encode_options);
    auto verification = verifier_for(hir);
    verification.registry.signal_value_codecs[{owner_id, 11}] = F32;
    const auto module = native_module(bytes, verification);
    KeelKviewBinding binding{&module, &owner, sizeof(owner), owner_id};
    KeelKviewHost host{};
    host.platform_mask = PLATFORM_SIM;
    host.read_signal = [](void*, KeelKviewLocation loc, uint64_t owner_type, uint32_t id,
                           uint64_t handle, KeelKviewValue* out) {
        if (loc.structural_slot_id != 1 || owner_type != owner_id || id != 11 ||
            handle != UINT64_C(0xa123456789abcdef)) return false;
        *out = {KEEL_KVIEW_F32, f32(9.5f), {"side data", 9}};
        return true;
    };

    alignas(KeelKviewOp) Arena arena;
    KeelKviewFrame frame{};
    auto execute = [&] {
        return keel_kview_execute(&binding, &host, nullptr, arena.data() + 1,
                                 arena.size() - 1, &frame);
    };
    check(execute() == KEEL_KVIEW_OK, "first native frame");
    const auto first = frame.stats;

#if defined(KVIEW_ASAN_HEAP_HOOKS)
    heap_calls.store(0, std::memory_order_relaxed);
    watch_heap.store(true, std::memory_order_relaxed);
#endif
    bool steady = true;
    for (unsigned i = 0; i < 64; ++i) {
        const auto status = execute();
        steady &= status == KEEL_KVIEW_OK && frame.stats.heap_allocs == 0 &&
                  frame.stats.nodes_emitted == first.nodes_emitted &&
                  frame.stats.steps_executed == first.steps_executed &&
                  frame.stats.arena_bytes_used == first.arena_bytes_used;
    }
#if defined(KVIEW_ASAN_HEAP_HOOKS)
    watch_heap.store(false, std::memory_order_relaxed);
    check(heap_calls.load(std::memory_order_relaxed) == 0, "ASan observed no steady-state allocations");
#endif
    check(steady && first.nodes_emitted == 8 && first.steps_executed > 0 &&
              first.arena_bytes_used > frame.op_count * sizeof(KeelKviewOp),
          "steady-state native stats");
    check(reinterpret_cast<uintptr_t>(frame.ops) % alignof(KeelKviewOp) == 0, "aligned op records");

    backing.reset();
    owner.short_text = {};
    const std::array<std::string_view, 9> expected = {
        "style", "literal", "sim", "-9007199254740993 count", short_text, long_text,
        "-17", "18446744073709551615", "0x1.4p+1",
    };
    check(std::ranges::equal(text_ops(frame), expected), "owned text outlives native backing");
    for (const auto& op : ops(frame)) {
        if (op.kind != KEEL_KVIEW_SET_TEXT) continue;
        const auto text = op.data.value.text;
        const auto offset = reinterpret_cast<uintptr_t>(text.data) -
                            reinterpret_cast<uintptr_t>(arena.data());
        check(offset < arena.size() && text.length < arena.size() - offset &&
                  text.data[text.length] == '\0', "emitted text is arena-owned");
    }
    check(prop(frame, PropertyId::WindowDrag).data.value.bits == 1 &&
              prop(frame, PropertyId::Items).data.value.bits == 8 &&
              prop(frame, PropertyId::Width).data.value.bits == f32(2.25f) &&
              prop(frame, PropertyId::Height).data.value.bits == f32(9.5f) &&
              !prop(frame, PropertyId::Height).data.value.text.data &&
              prop(frame, PropertyId::Backdrop).data.value.bits == 7 &&
              prop(frame, PropertyId::WhenBranch).data.value.bits == 1,
          "typed scalar writes match native values");
    const auto& style = prop(frame, PropertyId::Bg);
    check(style.data.value.bits == 0x123456ff && style.dirty_tier == static_cast<uint8_t>(DIRTY_PAINT) &&
              style.boundary_flags == (BOUNDARY_RELAYOUT_RIGID | BOUNDARY_REPAINT_LAYER),
          "style keeps property tier and node boundary");
    unsigned opens = 0, closes = 0;
    for (const auto& op : ops(frame)) {
        if (op.kind == KEEL_KVIEW_CREATE_NODE) {
            check(op.primitive == opens && op.location.structural_slot_id == opens + 1,
                  "all eight primitive tags and slots round trip");
            ++opens;
        } else if (op.kind == KEEL_KVIEW_CLOSE_NODE) {
            check(op.primitive == closes && op.location.structural_slot_id == closes + 1,
                  "close matches node identity");
            ++closes;
        }
    }
    check(opens == 8 && closes == 8 && frame.ops[0].dirty_tier == static_cast<uint8_t>(DIRTY_TREE),
          "flat create and close sequence");

    binding.owner_size = 0;
    check(execute() == KEEL_KVIEW_BINDING_ERROR && !frame.ops && !frame.op_count,
          "truncated Owner is rejected without publishing a frame");
    check(keel_kview_execute(&binding, &host, nullptr, arena.data(), 1, &frame) == KEEL_KVIEW_ARENA_FULL &&
              !frame.ops && !frame.op_count, "arena exhaustion is recoverable");
}

void test_arithmetic_errors() {
    struct Case { CodecId codec; ExprOp op; uint64_t lhs; uint64_t rhs; };
    const std::array cases = {
        Case{I64, Divide, 3, 0},
        Case{I64, Divide, uint64_t{1} << 63, UINT64_MAX},
        Case{I64, Add, static_cast<uint64_t>(INT64_MAX), 1},
        Case{I32, Subtract, uint32_t{1} << 31, 1},
        Case{U32, Multiply, UINT32_MAX, 2},
        Case{U64, Subtract, 0, 1},
    };
    Arena arena;
    const KeelKviewHost host{};
    for (const auto& test : cases) {
        auto hir = unit();
        auto root = node(1, Text);
        root.rx_bindings = {as_text({scalar(test.codec, test.lhs), scalar(test.codec, test.rhs),
                                    expr(test.op), expr(ToString)})};
        hir.templates = {{1, {root}}};
        auto verification = verifier_for(hir);
        const auto bytes = encode_kview_module(hir);
        const auto module = native_module(bytes, verification);
        const KeelKviewBinding binding{&module, nullptr, 0, 0};
        KeelKviewFrame frame{};
        check(keel_kview_execute(&binding, &host, nullptr, arena.data(), arena.size(), &frame) ==
                  KEEL_KVIEW_ARITHMETIC_ERROR && !frame.ops, "checked integer arithmetic aborts frame");
    }
}

struct ControlHost {
    const KeelKviewModule* child;
    std::array<uint64_t, 3> keys{30, 0, UINT64_MAX};
    unsigned events = 0;
    uint64_t event_key = 0;
};

bool resolve_control_callback(void*, uint64_t id, uint64_t signature, KeelKviewCallbackRole role,
                              KeelKviewCallback* callback) {
    static constexpr KeelKviewCodec event_params[] = {KEEL_KVIEW_U32};
    static constexpr KeelKviewCodec thunk_params[] = {KEEL_KVIEW_STRING};
    if (id == 16 && signature == 93 && role == KEEL_KVIEW_EVENT_VOID) {
        *callback = {event_params, 1, {}, true,
            [](void* context, KeelKviewLocation loc, const KeelKviewValue* args, size_t count,
               KeelKviewValue* result) {
                if (count != 1 || args[0].bits != 5 || result || !loc.scope ||
                    loc.scope->kind != KEEL_KVIEW_EACH_SCOPE || loc.scope->structural_slot_id != 22)
                    return false;
                auto& data = *static_cast<ControlHost*>(context);
                ++data.events;
                data.event_key = loc.scope->key;
                return true;
            }};
        return true;
    }
    if (id == 17 && signature == 94 && role == KEEL_KVIEW_PURE_MEMO) {
        *callback = {thunk_params, 1, KEEL_KVIEW_STRING, true,
            [](void*, KeelKviewLocation loc, const KeelKviewValue* args, size_t count,
               KeelKviewValue* result) {
                if (count != 1 || !result || !loc.scope || loc.scope->kind != KEEL_KVIEW_EACH_SCOPE)
                    return false;
                *result = args[0];
                return true;
            }};
        return true;
    }
    return false;
}

void test_control_flow() {
    struct Owner { bool which = true; uint32_t count = 3; } owner;
    auto hir = unit({
        field(1, Bool, alignof(bool), offsetof(Owner, which), sizeof(owner.which)),
        field(2, U32, alignof(uint32_t), offsetof(Owner, count), sizeof(owner.count)),
    });
    hir.child_imports = {{461, 692, "imported_child"}};
    hir.callback_imports = {{16, 93, CallbackRole::EventVoid, true, "select"},
                            {17, 94, CallbackRole::PureMemoThunk, true, "label"}};
    auto root = node(1, View);
    root.children = {
        {ChildKind::When, 9, 6, 21, {expr(ReadField, 0), expr(Not), scalar(Bool, 0),
                                    expr(Or), scalar(I32, 17), scalar(I32, 18), expr(Less), expr(And)}},
        {ChildKind::Each, 7, kNoIndex, 22, {expr(ReadField, 1)}},
        {ChildKind::View, 0, kNoIndex, 23, {}},
    };
    auto item = node(2, Text);
    item.rx_bindings = {as_text({string("row"), expr(DispatchThunk, 1), string("!"), expr(Concat)})};
    item.event_bindings = {{41, 0}};
    hir.templates = {{3, {root}}, {6, {text_node(2, "else")}}, {9, {text_node(2, "then")}},
                     {7, {item}}};

    auto child_hir = unit();
    child_hir.templates = {{12, {text_node(2, "child")}}};
    const auto child_bytes = encode_kview_module(child_hir);
    auto child_verification = verifier_for(child_hir);
    const auto child_module = native_module(child_bytes, child_verification);

    const auto bytes = encode_kview_module(hir);
    auto verification = verifier_for(hir);
    verification.registry.callback_imports = {{hir.callback_imports[0], {U32}, std::nullopt},
                                               {hir.callback_imports[1], {GermanString24}, GermanString24}};
    const auto module = native_module(bytes, verification);
    const KeelKviewBinding binding{&module, &owner, sizeof(owner), owner_id};
    ControlHost data{&child_module};
    KeelKviewHost host{};
    host.context = &data;
    host.generation = 110;
    host.resolve_callback = resolve_control_callback;
    host.resolve_child = [](void* context, KeelKviewLocation loc, uint64_t id, uint64_t hash,
                            KeelKviewBinding* out) {
        if (loc.structural_slot_id != 23 || loc.scope || id != 461 || hash != 692) return false;
        *out = {static_cast<ControlHost*>(context)->child, nullptr, 0, 0};
        return true;
    };
    host.each_key = [](void* context, KeelKviewLocation loc, uint32_t ordinal, uint64_t* key) {
        auto& keys = static_cast<ControlHost*>(context)->keys;
        if (loc.structural_slot_id != 22 || loc.scope || ordinal >= keys.size()) return false;
        *key = keys[ordinal];
        return true;
    };

    Arena arena;
    KeelKviewFrame frame{};
    auto execute = [&] {
        return keel_kview_execute(&binding, &host, nullptr, arena.data(), arena.size(), &frame);
    };
    auto check_output = [&](std::string_view branch, uint32_t template_id) {
        check(text_ops(frame) == std::vector<std::string_view>{branch, "row!", "row!", "row!", "child"} &&
                  frame.stats.nodes_emitted == 6, "branch, keyed items and imported child execute");
        std::array<const KeelKviewOp*, 3> events{};
        size_t index = 0;
        for (const auto& op : ops(frame)) {
            if (!op.location.scope) continue;
            const auto& scope = *op.location.scope;
            check(!scope.parent && op.location.structural_slot_id == 2, "local slot within scope");
            if (scope.kind == KEEL_KVIEW_WHEN_SCOPE)
                check(scope.structural_slot_id == 21 && scope.key == template_id, "branch scope");
            if (scope.kind == KEEL_KVIEW_CHILD_SCOPE)
                check(scope.structural_slot_id == 23 && scope.key == 461, "child scope");
            if (op.kind != KEEL_KVIEW_BIND_EVENT) continue;
            check(index < events.size() && scope.kind == KEEL_KVIEW_EACH_SCOPE &&
                      scope.structural_slot_id == 22 && scope.key == data.keys[index],
                  "each key follows item order");
            check(op.data.event.callback_id == 16 && op.data.event.signature_id == 93 &&
                      op.data.event.event_id == 41 && op.data.event.generation == host.generation,
                  "CIMP event identity round trips");
            events[index++] = &op;
        }
        check(index == events.size(), "one event binding per row");
        return events;
    };

    check(execute() == KEEL_KVIEW_OK, "initial control frame");
    auto events = check_output("else", 6);
    const KeelKviewValue args[] = {{KEEL_KVIEW_U32, 5, {}}};
    check(keel_kview_dispatch_event(&host, nullptr, events[0], args, 1) == KEEL_KVIEW_OK &&
              data.events == 1 && data.event_key == 30, "event dispatch receives keyed location");
    ++host.generation;
    check(keel_kview_dispatch_event(&host, nullptr, events[0], args, 1) == KEEL_KVIEW_STALE_EVENT &&
              data.events == 1, "stale event cannot invoke current callback");

    owner.which = false;
    std::ranges::rotate(data.keys, data.keys.begin() + 1);
    check(execute() == KEEL_KVIEW_OK, "reordered control frame");
    events = check_output("then", 9);
    check(keel_kview_dispatch_event(&host, nullptr, events[2], args, 1) == KEEL_KVIEW_OK &&
              data.events == 2 && data.event_key == 30, "key retains identity after reorder");

    data.keys[2] = data.keys[0];
    check(execute() == KEEL_KVIEW_DUPLICATE_KEY && !frame.ops && !frame.op_count,
          "duplicate list key aborts frame");
    owner.count = 0;
    check(execute() == KEEL_KVIEW_OK && text_ops(frame) == std::vector<std::string_view>{"then", "child"},
          "empty Each emits no item");
}

struct PackageSigner {
    std::array<uint8_t, KEEL_ED25519_SEED_SIZE> seed{11, 52, 93};
    KeelViewTrustedRoot root{{'k', 'v', 'i', 'e', 'w', '-', 'v', 'm'}, {}};

    PackageSigner() { keel_ed25519_public_key_from_seed(root.public_key, seed.data()); }

    Bytes sign(const Bytes& payload) const {
        constexpr size_t signature = 5 + KEEL_VPKG_KEY_ID_SIZE;
        constexpr size_t lengths = signature + KEEL_ED25519_SIGNATURE_SIZE;
        constexpr std::string_view manifest = R"({"name":"vm-test"})";
        Bytes package(KEEL_VPKG_HEADER_SIZE);
        std::memcpy(package.data(), "KVPK", 4);
        package[4] = KEEL_VPKG_VERSION;
        std::copy(std::begin(root.key_id), std::end(root.key_id), package.begin() + 5);
        const auto write_length = [&](size_t offset, size_t size) {
            for (unsigned i = 0; i < 4; ++i)
                package[offset + i] = static_cast<uint8_t>(size >> (i * 8));
        };
        write_length(lengths, payload.size());
        write_length(lengths + 4, manifest.size());
        package.insert(package.end(), manifest.begin(), manifest.end());
        package.insert(package.end(), payload.begin(), payload.end());
        Bytes message(package.begin(), package.begin() + signature);
        message.insert(message.end(), package.begin() + lengths, package.end());
        keel_ed25519_sign(package.data() + signature, seed.data(), message.data(), message.size());
        return package;
    }
};

struct SignedModule {
    Bytes package;
    KeelKviewModule module{};
    Verification verification;

    SignedModule(const PackageSigner& signer, const ViewHirUnit& hir, Verification verifier)
        : verification(std::move(verifier)) {
        KviewEncodeOptions options;
        options.required_features = FEAT_SANDBOX_PKG;
        const auto payload = encode_kview_module(hir, options);
        package = signer.sign(payload);
        KeelViewPackageStatus envelope{};
        const auto status = keel_kview_prepare_package(&module, package.data(), package.size(),
                                                      &signer.root, 1, verify, &verification, &envelope);
        if (status != KEEL_KVIEW_OK)
            throw std::runtime_error("Signed module rejected: " + verification.diagnostic);
        check(envelope == KEEL_VPKG_OK && verification.calls == 1 && verification.sandbox &&
                  verification.bytes == package.data() + package.size() - payload.size() &&
                  verification.size == payload.size(),
              "sandbox verifier sees exactly the signed payload");
    }
};

KeelKviewStatus sandbox_frame(const KeelKviewModule& module, const KeelKviewHost& host,
                             KeelViewBudget& budget, Arena& arena, KeelKviewFrame& frame) {
    // The transport uses schema slots even when a populated Owner is supplied.
    const uint64_t unrelated_owner = UINT64_C(0xdeadbeef);
    const KeelKviewBinding binding{&module, &unrelated_owner, sizeof(unrelated_owner), owner_id};
    keel_view_budget_begin_event(&budget);
#if defined(KVIEW_ASAN_HEAP_HOOKS)
    heap_calls.store(0, std::memory_order_relaxed);
    watch_heap.store(true, std::memory_order_relaxed);
#endif
    const auto status = keel_kview_execute(&binding, &host, &budget, arena.data(), arena.size(), &frame);
#if defined(KVIEW_ASAN_HEAP_HOOKS)
    watch_heap.store(false, std::memory_order_relaxed);
    check(heap_calls.load(std::memory_order_relaxed) == 0, "sandbox frame makes no heap allocations");
#endif
    check(frame.stats.heap_allocs == 0 && frame.stats.steps_executed == budget.event_steps_used,
          "sandbox frame reports exact charged steps");
    if (status != KEEL_KVIEW_OK)
        check(frame.ops == nullptr && frame.op_count == 0, "failed sandbox frame is never published");
    return status;
}

void test_agent_modules() {
    static_assert(KEEL_KVIEW_PURE_CHANGE_VALIDATOR ==
                  static_cast<int>(CallbackRole::PureChangeValidator));
    static_assert(KEEL_KVIEW_AGENT_ACTION_ENTRY == static_cast<int>(CallbackRole::AgentActionEntry));
    auto hir = unit();
    hir.templates = {{10, {text_node(21, "Preferences")}}};
    const auto legacy = encode_kview_module(hir);
    check(KviewModuleView::read(legacy).header().wire_minor == 0, "legacy module uses v1.0");

    hir.callback_imports = {{1, 2, CallbackRole::AgentActionEntry, true, "apply"}};
    auto& descriptor = hir.agent_descriptors.emplace_back();
    descriptor.template_id = 10;
    descriptor.structural_slot_id = 21;
    descriptor.component_kind = "settings";
    descriptor.label_expr.text = "Preferences";
    descriptor.policy_kind = AgentPolicyKind::Confirm;
    descriptor.confirm_expr = AgentBinding{AgentBindingKind::StaticString, "Apply?"};
    descriptor.actions = {{"apply", 0, {Bool}}};
    const auto optional = encode_kview_module(hir);
    const auto view = KviewModuleView::read(optional);
    check(view.header().wire_minor == 1 && !(view.header().required_features & FEAT_AGENT_SCHEMA),
          "v1.1 module has optional AGNT");
    const auto agnt = *view.section(SectionTag::AGNT);
    // AGNT is last in the encoder's directory.
    const size_t entry = kKviewHeaderSize + (view.header().section_count - 1u) * kKviewDirectoryEntrySize;
    const auto patch = [](Bytes& bytes, size_t offset, uint32_t value) {
        for (unsigned i = 0; i < 4; ++i)
            bytes.at(offset + i) = static_cast<uint8_t>(value >> (i * 8));
    };
    auto unfamiliar = optional;
    patch(unfamiliar, entry, 0x12345678);

    auto verification = verifier_for(hir);
    verification.registry.callback_imports = {{hir.callback_imports.front(), {Bool}, std::nullopt}};
    Arena arena;
    KeelKviewHost host{};
    unsigned resolved = 0;
    host.context = &resolved;
    host.resolve_callback = [](void* context, uint64_t, uint64_t, KeelKviewCallbackRole, KeelKviewCallback*) {
        ++*static_cast<unsigned*>(context);
        return false;
    };
    KeelKviewFrame frame{};
    for (const auto* bytes : std::array<const Bytes*, 3>{&legacy, &optional, &unfamiliar}) {
        const auto module = native_module(*bytes, verification);
        if (bytes == &optional) {
            check(module.agents.bytes == optional.data() + agnt.offset &&
                      module.agents.length == agnt.length && module.agents.count == agnt.count,
                  "VM retains the verified optional AGNT section");
        } else {
            check(!module.agents.bytes, "legacy and unknown optional tags have no AGNT view");
        }
        const KeelKviewBinding binding{&module, nullptr, 0, 0};
        check(keel_kview_execute(&binding, &host, nullptr, arena.data(), arena.size(), &frame) == KEEL_KVIEW_OK &&
                  frame.op_count == 3 && frame.stats.nodes_emitted == 1 &&
                  text_ops(frame) == std::vector<std::string_view>{"Preferences"},
              "v1.0 and v1.1 render the same frame");
        check(resolved == 0, "mount does not resolve agent actions");
    }

    auto bad = optional;
    patch(bad, agnt.offset + 28, UINT32_MAX);
    KeelKviewModule refused = native_module(optional, verification);
    check(keel_kview_prepare_native(&refused, bad.data(), bad.size(), verify, &verification) ==
              KEEL_KVIEW_MODULE_REJECTED && !refused.mode && !refused.agents.bytes &&
              verification.diagnostic.find("AGNT action table offset") != std::string::npos,
          "malformed optional AGNT fails verification before mount");
    const auto check_envelope = [&](const Bytes& bytes) {
        const auto calls = verification.calls;
        check(keel_kview_prepare_native(&refused, bytes.data(), bytes.size(), verify, &verification) ==
                  KEEL_KVIEW_MODULE_REJECTED && verification.calls == calls && !refused.mode,
              "VM rejects invalid AGNT envelope before calling the verifier");
    };
    bad = optional;
    bad[6] = 0;
    check_envelope(bad);
    bad[6] = 2;
    check_envelope(bad);
    bad = optional;
    bad[4] = 2;
    check_envelope(bad);
    bad = optional;
    patch(bad, 8, UINT32_C(1) << 31);
    check_envelope(bad);
    bad = legacy;
    bad[6] = 1;
    patch(bad, 8, FEAT_AGENT_SCHEMA);
    check_envelope(bad);

    const PackageSigner signer;
    KviewEncodeOptions options;
    options.required_features = FEAT_SANDBOX_PKG;
    options.require_agent_schema = true;
    auto payload = encode_kview_module(hir, options);
    const auto package = signer.sign(payload);
    KeelKviewModule module{};
    KeelViewPackageStatus envelope{};
    check(keel_kview_prepare_package(&module, package.data(), package.size(), &signer.root, 1,
                                   verify, &verification, &envelope) == KEEL_KVIEW_OK &&
              envelope == KEEL_VPKG_OK && verification.sandbox && module.agents.count == 1,
          "signed v1.1 package can require AGNT");
    KeelViewBudget budget;
    keel_view_budget_init(&budget, nullptr, 0);
    check(sandbox_frame(module, host, budget, arena, frame) == KEEL_KVIEW_OK &&
              text_ops(frame) == std::vector<std::string_view>{"Preferences"} && resolved == 0,
          "required AGNT does not invoke agent actions during package mount");
    const auto signed_agents = KviewModuleView::read(payload).section(SectionTag::AGNT);
    patch(payload, signed_agents->offset + 4, 22);
    const auto invalid_package = signer.sign(payload);
    check(keel_kview_prepare_package(&refused, invalid_package.data(), invalid_package.size(), &signer.root, 1,
                                   verify, &verification, &envelope) == KEEL_KVIEW_MODULE_REJECTED &&
              envelope == KEEL_VPKG_OK && !refused.mode &&
              verification.diagnostic.find("AGNT template or structural slot") != std::string::npos,
          "a valid package signature cannot admit malformed AGNT");
}

void test_signed_packages() {
    const PackageSigner signer;
    auto hir = unit({field(500, GermanString24, 8, 4096, sizeof(keel_str_t))});
    hir.callback_imports = {{121, 74, CallbackRole::EventVoid, true, "activate"}};
    auto root = node(1, View);
    root.rx_bindings = {as_text({expr(ReadField, 0)})};
    root.event_bindings = {{42, 0}};
    root.children = {{ChildKind::Node, 1, kNoIndex, 0, {}}};
    auto image = node(2, Image);
    constexpr std::string_view allowed_url = "https://images.example.test/path";
    image.props = {text_prop(std::string(allowed_url))};
    hir.templates = {{1, {root, image}}};
    auto verification = verifier_for(hir);
    verification.registry.callback_imports = {{hir.callback_imports[0], {}, std::nullopt}};
    const SignedModule signed_view(signer, hir, verification);

    struct HostData { unsigned invocations = 0; } data;
    KeelKviewHost host{};
    host.context = &data;
    host.generation = 11;
    // An ordinary text value that resembles a URL must still render as text.
    static constexpr std::string_view caption = "https://unlisted.test/visible-as-text";
    host.read_slot = [](void*, KeelKviewLocation loc, uint64_t owner_type, uint32_t field_id,
                        KeelKviewCodec codec, KeelKviewValue* out) {
        if (owner_type != owner_id || field_id != 500 || codec != KEEL_KVIEW_STRING ||
            loc.scope || loc.structural_slot_id != 1) return false;
        *out = {codec, 0, {caption.data(), caption.size()}};
        return true;
    };
    host.resolve_callback = [](void*, uint64_t id, uint64_t signature, KeelKviewCallbackRole role,
                               KeelKviewCallback* out) {
        if (id != 121 || signature != 74 || role != KEEL_KVIEW_EVENT_VOID) return false;
        *out = {nullptr, 0, {}, true,
            [](void* context, KeelKviewLocation loc, const KeelKviewValue*, size_t count,
               KeelKviewValue* result) {
                if (loc.scope || loc.structural_slot_id != 1 || count || result) return false;
                ++static_cast<HostData*>(context)->invocations;
                return true;
            }};
        return true;
    };

    const char* hosts[] = {"images.example.test"};
    KeelViewBudget budget;
    keel_view_budget_init(&budget, hosts, std::size(hosts));
    budget.max_view_nodes = 2;
    budget.max_view_depth = 2;
    Arena arena;
    KeelKviewFrame frame{};
    for (unsigned i = 0; i < 2; ++i) {
        check(sandbox_frame(signed_view.module, host, budget, arena, frame) == KEEL_KVIEW_OK &&
                  budget.live_view_nodes == 2 && budget.current_depth == 0 &&
                  frame.stats.nodes_emitted == 2 &&
                  text_ops(frame) == std::vector<std::string_view>{caption, allowed_url},
              "signed image and schema slot render at exact quota");
    }
    const auto event = std::ranges::find(ops(frame), KEEL_KVIEW_BIND_EVENT, &KeelKviewOp::kind);
    check(event != ops(frame).end() && event->data.event.sandboxed, "sandbox event token");
    check(keel_kview_dispatch_event(&host, nullptr, &*event, nullptr, 0) == KEEL_KVIEW_INVALID_ARGUMENT,
          "package dispatch requires budget");
    check(keel_kview_dispatch_event(&host, &budget, &*event, nullptr, 0) == KEEL_KVIEW_OK &&
              data.invocations == 1, "permitted package callback runs");
    budget.max_event_steps = budget.event_steps_used;
    check(keel_kview_dispatch_event(&host, &budget, &*event, nullptr, 0) == KEEL_KVIEW_STEP_LIMIT &&
              data.invocations == 1, "exhausted package event cannot dispatch");
    const KeelKviewBinding binding{&signed_view.module, nullptr, 0, 0};
    check(keel_kview_execute(&binding, &host, nullptr, arena.data(), arena.size(), &frame) ==
              KEEL_KVIEW_INVALID_ARGUMENT && !frame.ops, "package execution requires budget");

    KeelKviewModule refused = signed_view.module;
    Bytes tampered = signed_view.package;
    tampered.back() ^= 1;
    KeelViewPackageStatus envelope{};
    check(keel_kview_prepare_package(&refused, tampered.data(), tampered.size(), &signer.root, 1,
                                   verify, &verification, &envelope) == KEEL_KVIEW_PACKAGE_REJECTED &&
              envelope == KEEL_VPKG_ERR_BAD_SIG && verification.calls == 0 && !refused.mode,
          "tampered package never reaches the bytecode verifier");

    // Without a sandbox feature flag, only the verifier's explicit mode
    // blocks this private callback in the otherwise valid module.
    hir.callback_imports[0].package_callable = false;
    const auto private_payload = encode_kview_module(hir);
    check(bool(verify_kview_module(private_payload, verification.registry, false)),
          "private callback is valid for native use");
    const auto private_package = signer.sign(private_payload);
    check(keel_kview_prepare_package(&refused, private_package.data(), private_package.size(), &signer.root,
                                   1, verify, &verification, &envelope) == KEEL_KVIEW_MODULE_REJECTED &&
              envelope == KEEL_VPKG_OK && verification.calls == 1 && verification.sandbox && !refused.mode,
          "valid signature cannot authorize a sandbox-private callback");
    const auto& authenticated = signed_view.verification;
    check(keel_kview_prepare_native(&refused, authenticated.bytes, authenticated.size, verify,
                                  &verification) == KEEL_KVIEW_MODULE_REJECTED && !refused.mode,
          "package-only bytecode cannot enter native mode");
}

void test_sandbox_limits() {
    const PackageSigner signer;
    KeelKviewHost host{};
    Arena arena;
    KeelKviewFrame frame{};
    KeelViewBudget budget;
    const char* hosts[] = {"images.example.test"};
    keel_view_budget_init(&budget, hosts, std::size(hosts));
    budget.live_view_nodes = 2;
    budget.current_depth = 1;
    const auto check_failure = [&](const KeelKviewModule& module, KeelKviewStatus expected) {
        check(sandbox_frame(module, host, budget, arena, frame) == expected,
              "sandbox breach returns its exact status");
        check(budget.live_view_nodes == 2 && budget.current_depth == 1,
              "sandbox failure preserves the last live tree and outer depth");
    };

    auto hir = unit();
    hir.templates = {{1, {node(1, View), node(2, Overlay), node(3, Canvas)}}};
    const SignedModule too_many_nodes(signer, hir, verifier_for(hir));
    budget.max_view_nodes = 2;
    check_failure(too_many_nodes.module, KEEL_KVIEW_NODE_LIMIT);
    check(frame.stats.nodes_emitted == 2 && frame.stats.steps_executed == 5, "third create is metered");

    budget.max_event_steps = 1;
    check_failure(too_many_nodes.module, KEEL_KVIEW_STEP_LIMIT);
    check(frame.stats.nodes_emitted == 1 && frame.stats.steps_executed == 1, "next opcode is blocked");
    budget.max_event_steps = 100;

    auto root = node(1, View);
    root.children = {{ChildKind::When, 2, kNoIndex, 3, {scalar(Bool, 1)}}};
    hir.templates = {{1, {root}}, {2, {}}};
    const SignedModule empty_branch(signer, hir, verifier_for(hir));
    budget.max_view_depth = 2;
    check_failure(empty_branch.module, KEEL_KVIEW_DEPTH_LIMIT);
    check(frame.stats.nodes_emitted == 1, "empty template still consumes depth");

    root.children = {{ChildKind::Each, 2, kNoIndex, 3, {scalar(U32, UINT32_MAX)}}};
    hir.templates = {{1, {root}}, {2, {}}};
    const SignedModule empty_loop(signer, hir, verifier_for(hir));
    budget.max_view_depth = 30;
    check_failure(empty_loop.module, KEEL_KVIEW_STEP_LIMIT);
    check(frame.stats.nodes_emitted == 1, "empty Each is still subject to steps");

    root.children = {{ChildKind::Each, 2, kNoIndex, 3, {scalar(U32, 20000)}}};
    hir.templates = {{1, {root}}, {2, {node(4, Text)}}};
    const SignedModule oversized_list(signer, hir, verifier_for(hir));
    unsigned keys_read = 0;
    host.context = &keys_read;
    host.each_key = [](void* context, KeelKviewLocation, uint32_t ordinal, uint64_t* key) {
        ++*static_cast<unsigned*>(context);
        *key = ordinal;
        return true;
    };
    check_failure(oversized_list.module, KEEL_KVIEW_NODE_LIMIT);
    check(frame.stats.nodes_emitted == 2 && keys_read == 2,
          "large keyed Each meters visited items before reserving unvisited keys");
    host = {};

    root.children = {{ChildKind::View, 0, kNoIndex, 3, {}}};
    hir.templates = {{1, {root}}};
    hir.child_imports = {{52, 93, "recursive_child"}};
    SignedModule recursive_child(signer, hir, verifier_for(hir));
    host.context = &recursive_child.module;
    host.resolve_child = [](void* context, KeelKviewLocation loc, uint64_t id, uint64_t hash,
                            KeelKviewBinding* out) {
        if (loc.structural_slot_id != 3 || id != 52 || hash != 93) return false;
        *out = {static_cast<const KeelKviewModule*>(context), nullptr, 0, 0};
        return true;
    };
    budget.max_view_depth = 4;
    check_failure(recursive_child.module, KEEL_KVIEW_DEPTH_LIMIT);
    check(frame.stats.nodes_emitted == 2, "recursive imported child stays within combined depth");

    const auto native_bytes = encode_kview_module(hir);
    auto native_verifier = verifier_for(hir);
    auto native_child = native_module(native_bytes, native_verifier);
    host.context = &native_child;
    check_failure(recursive_child.module, KEEL_KVIEW_BINDING_ERROR);
    check(frame.stats.nodes_emitted == 1, "package cannot invoke a native-only child");

    host = {};
    budget.max_view_depth = 30;
    constexpr std::string_view disallowed = "https://unlisted.test/image";
    enum class Write { Literal, Platform, Style, Reactive, EmbeddedNul, HostSink };
    for (auto write : {Write::Literal, Write::Platform, Write::Style, Write::Reactive,
                       Write::EmbeddedNul, Write::HostSink}) {
        auto url_hir = unit();
        auto image = node(1, Image);
        switch (write) {
            case Write::Literal:
                image.props = {text_prop(std::string(disallowed))};
                break;
            case Write::Platform:
                image.platform_bags = {{PLATFORM_SIM, {text_prop(std::string(disallowed))}}};
                host.platform_mask = PLATFORM_SIM;
                break;
            case Write::Style:
                url_hir.style_constants = {{{text_prop(std::string(disallowed))}}};
                image.style_idx = 0;
                break;
            case Write::Reactive:
                image.rx_bindings = {as_text({string("https://"), string("unlisted.test/image"), expr(Concat)})};
                break;
            case Write::EmbeddedNul: {
                constexpr char url[] = "https://images.example.test/a\0trailing-data";
                image.props = {text_prop(std::string(url, sizeof(url) - 1))};
                break;
            }
            case Write::HostSink:
                image.primitive = Input;
                image.props = {text_prop(std::string(disallowed))};
                host.is_url_property = [](void*, KeelKviewPrimitive primitive, uint16_t property) {
                    return primitive == KEEL_KVIEW_INPUT && property == static_cast<uint16_t>(PropertyId::Text);
                };
                break;
        }
        url_hir.templates = {{1, {std::move(image)}}};
        const SignedModule denied(signer, url_hir, verifier_for(url_hir));
        check_failure(denied.module, KEEL_KVIEW_EGRESS_DENIED);
    }

    constexpr uint32_t nesting = 24;
    auto deep_hir = unit();
    ViewTemplate deep{1, {}};
    for (uint32_t i = 0; i < nesting; ++i) {
        auto view = node(i, View);
        if (i + 1 < nesting) view.children = {{ChildKind::Node, i + 1, kNoIndex, 0, {}}};
        deep.nodes.push_back(std::move(view));
    }
    ReactiveBinding sum{PropertyId::Items, DIRTY_TREE, {}};
    for (uint32_t i = 0; i < nesting; ++i) sum.expression.push_back(scalar(U32, 1));
    for (uint32_t i = 1; i < nesting; ++i) sum.expression.push_back(expr(Add));
    deep.nodes.back().rx_bindings.push_back(std::move(sum));
    deep_hir.templates.push_back(std::move(deep));
    const SignedModule deep_package(signer, deep_hir, verifier_for(deep_hir));
    budget.max_view_nodes = nesting;
    budget.max_view_depth = 18;
    check_failure(deep_package.module, KEEL_KVIEW_DEPTH_LIMIT);
    check(frame.stats.nodes_emitted == 17, "direct node nesting grows until the depth limit");
    budget.max_view_depth = nesting + 1;
    check(sandbox_frame(deep_package.module, host, budget, arena, frame) == KEEL_KVIEW_OK &&
              budget.current_depth == 1 && budget.live_view_nodes == nesting &&
              prop(frame, PropertyId::Items).data.value.bits == nesting,
          "larger node and expression stacks remain in the frame arena");
}

} // namespace

int main() {
    try {
#if defined(KVIEW_ASAN_HEAP_HOOKS)
        check(__sanitizer_install_malloc_and_free_hooks(allocation, deallocation) > 0,
              "install ASan allocation hooks");
#endif
        test_native_fields();
        test_arithmetic_errors();
        std::puts("PASS native offsets, German Strings, frame ownership and zero heap allocations");
        test_control_flow();
        std::puts("PASS When, keyed Each, CHLD and CIMP");
        test_agent_modules();
        std::puts("PASS KVW1 v1.0 and v1.1 rendering with verified AGNT");
        test_signed_packages();
        test_sandbox_limits();
        std::puts("PASS signed package admission, sandbox budgets and egress");
    } catch (const std::exception& error) {
        std::fprintf(stderr, "FAIL %s\n", error.what());
        return 1;
    }
}
