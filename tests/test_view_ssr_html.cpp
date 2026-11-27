#include "keel/view_backend/html_emitter.hpp"

#include "keel/common/sha256.hpp"
#include "keel/runtime/rt_types.h"
#include "keel/view_backend/kview_verifier.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <iomanip>
#include <iostream>
#include <new>
#include <source_location>

#ifdef _MSC_VER
#include <malloc.h>
#endif

namespace {

thread_local bool track_allocations = false;
thread_local size_t allocation_count = 0;

void* allocate(size_t size) {
    if (track_allocations) ++allocation_count;
    if (void* ptr = std::malloc(size ? size : 1)) return ptr;
    throw std::bad_alloc();
}

void* allocate_aligned(size_t size, size_t alignment) {
    if (track_allocations) ++allocation_count;
#ifdef _MSC_VER
    void* ptr = _aligned_malloc(size ? size : 1, alignment);
#else
    void* ptr = std::aligned_alloc(alignment, ((size ? size : 1) + alignment - 1) / alignment * alignment);
#endif
    if (ptr) return ptr;
    throw std::bad_alloc();
}

void free_aligned(void* ptr) noexcept {
#ifdef _MSC_VER
    _aligned_free(ptr);
#else
    std::free(ptr);
#endif
}

} // namespace

void* operator new(size_t size) { return allocate(size); }
void* operator new[](size_t size) { return allocate(size); }
void* operator new(size_t size, std::align_val_t align) { return allocate_aligned(size, size_t(align)); }
void* operator new[](size_t size, std::align_val_t align) { return allocate_aligned(size, size_t(align)); }
void operator delete(void* ptr) noexcept { std::free(ptr); }
void operator delete[](void* ptr) noexcept { std::free(ptr); }
void operator delete(void* ptr, size_t) noexcept { std::free(ptr); }
void operator delete[](void* ptr, size_t) noexcept { std::free(ptr); }
void operator delete(void* ptr, std::align_val_t) noexcept { free_aligned(ptr); }
void operator delete[](void* ptr, std::align_val_t) noexcept { free_aligned(ptr); }
void operator delete(void* ptr, size_t, std::align_val_t) noexcept { free_aligned(ptr); }
void operator delete[](void* ptr, size_t, std::align_val_t) noexcept { free_aligned(ptr); }

namespace {

using namespace keel::view_backend;
using namespace std::string_view_literals;
using enum CodecId;
using enum PropertyId;

void check(bool condition, std::string_view message = "check failed",
           const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": " << message << '\n';
    std::exit(EXIT_FAILURE);
}

template<class Function>
void rejects(Function function, const std::source_location location = std::source_location::current()) {
    try {
        function();
    } catch (const std::runtime_error&) {
        return;
    }
    check(false, "expected SSR compilation error", location);
}

size_t occurrences(std::string_view text, std::string_view value) {
    size_t count = 0;
    for (size_t pos = text.find(value); pos != text.npos; pos = text.find(value, pos + value.size())) ++count;
    return count;
}

ExprInstruction literal(CodecId codec, uint64_t bits) { return {ExprOp::Literal, {codec, bits, {}}, 0}; }

ExprInstruction literal(std::string_view value) {
    return {ExprOp::Literal, {GermanString24, 0, std::string(value)}, 0};
}

ExprInstruction field(uint32_t index) { return {ExprOp::ReadField, {}, index}; }

PropertyWrite prop(PropertyId id, const ExprInstruction& value) {
    return {id, property_schema(id)->dirty_tier, value.value};
}

PropertyWrite px(PropertyId id, float value) {
    return prop(id, literal(F32, std::bit_cast<uint32_t>(value)));
}

ViewNode node(uint32_t slot, PrimitiveKind kind = PrimitiveKind::View) {
    ViewNode value;
    value.structural_slot_id = slot;
    value.primitive = kind;
    return value;
}

ChildBinding child(uint32_t index) {
    ChildBinding value;
    value.index = index;
    return value;
}

void rx(ViewNode& target, PropertyId property, std::vector<ExprInstruction> expression) {
    target.rx_bindings.push_back({property, property_schema(property)->dirty_tier, std::move(expression)});
}

template<class T>
std::span<const std::byte> bytes(const T& value) { return std::as_bytes(std::span(&value, 1)); }

keel_str_t german_string(std::string_view value) {
    keel_str_t result{};
    if (value.size() <= KEEL_STR_INLINE_CAP) {
        if (!value.empty()) std::memcpy(result.u.sso.buf, value.data(), value.size());
        result.u.sso.meta = static_cast<uint8_t>(value.size());
    } else {
        result.u.view.ptr = reinterpret_cast<const uint8_t*>(value.data());
        result.u.view.len = static_cast<uint32_t>(value.size());
        result.u.view.meta = KEEL_STR_TAG_STATIC;
    }
    return result;
}

std::string render(const SsrCompiledView& view, const SsrDataSource& source = {}) {
    std::array<char, 8192> buffer;
    SsrBuffer out(buffer);
    check(render_ssr_stream(view, source, out) == SsrRenderResult::Ok, "SSR render failed");
    return std::string(out.written());
}

std::string_view class_for(std::string_view css, std::string_view declaration) {
    const auto found = css.find(declaration);
    check(found != css.npos && found >= 12, declaration);
    const auto token = css.substr(found - 12, 12);
    check(token.starts_with(".k_") && token.ends_with('{') &&
          token.find_first_not_of("0123456789abcdef", 3) == 11, "expected eight-digit CSS class hash");
    return token.substr(1, 10);
}

void test_static_css_and_ssg() {
    ViewHirUnit hir;
    auto column = node(1);
    column.children = {child(1), child(5), child(6), child(7)};
    column.props = {prop(Direction, literal(EnumTag32, 0)), px(Gap, 12)};
    auto row = node(2);
    row.children = {child(2)};
    row.props = {prop(Direction, literal(EnumTag32, 1)), px(Flex, 1)};
    auto container = node(3);
    container.children = {child(3)};
    container.style_idx = 0;
    container.boundary_flags = BOUNDARY_RELAYOUT_RIGID;
    auto inner = node(4);
    inner.children = {child(4)};
    inner.style_idx = 1;
    inner.boundary_flags = BOUNDARY_REPAINT_LAYER;
    auto text = node(5, PrimitiveKind::Text);
    rx(text, Text, {literal("你好 & "), literal("<world>"), {ExprOp::Concat, {}, 0}});
    auto image = node(6, PrimitiveKind::Image);
    image.props = {prop(Text, literal("A \"photo\""))};
    auto scroll = node(7, PrimitiveKind::Scroll);
    scroll.boundary_flags = BOUNDARY_REPAINT_LAYER | BOUNDARY_RELAYOUT_RIGID;
    rx(scroll, Gap, {literal(F32, std::bit_cast<uint32_t>(6.0f)),
                     literal(F32, std::bit_cast<uint32_t>(6.0f)), {ExprOp::Add, {}, 0}});
    auto input = node(8, PrimitiveKind::Input);
    input.props = {prop(Text, literal("a'b"))};
    hir.templates = {{50, {column, row, container, inner, text, image, scroll, input}}};
    hir.style_constants = {{
        {px(Padding, 16), px(Margin, -0.0f), px(Radius, 5), px(BorderWidth, 1), px(Width, 200),
         prop(Bg, literal(U32, 0x112233ff)), prop(Color, literal(U32, 0x010203ff)),
         prop(BorderColor, literal(U32, 0x405060ff)), prop(Shadow, literal(EnumTag32, 2)), px(Opacity, .5f),
         prop(Align, literal(EnumTag32, 2)), prop(Justify, literal(EnumTag32, 3))}
    }, {},
        {{prop(Color, literal(U32, 0xaabbccff))}}};
    hir.style_constants[1] = hir.style_constants[0];
    std::ranges::reverse(hir.style_constants[1].props);
    for (auto& property : hir.style_constants[1].props)
        if (property.property_id == Margin) property = px(Margin, 0);

    const std::array attrs{
        SsrAttributeBinding{{50, 5}, SsrWebAttribute::Href, {literal("/article?a=1&b=2")}},
        SsrAttributeBinding{{50, 5}, SsrWebAttribute::Rel, {literal("nofollow")}},
        SsrAttributeBinding{{50, 5}, SsrWebAttribute::AriaLabel, {literal("\"Open\"")}},
        SsrAttributeBinding{{50, 5}, SsrWebAttribute::DataTestId,
                            {literal("en"), literal("try"), {ExprOp::Concat, {}, 0}}},
        SsrAttributeBinding{{50, 6}, SsrWebAttribute::Src, {literal("https://example.test/photo.png")}}
    };
    std::array variants{
        SsrStyleVariantBinding{{50, 5}, SsrStyleVariant::Hover, 2},
        SsrStyleVariantBinding{{50, 5}, SsrStyleVariant::Dark, 2},
        SsrStyleVariantBinding{{50, 5}, SsrStyleVariant::FocusVisible, 2},
        SsrStyleVariantBinding{{50, 5}, SsrStyleVariant::Active, 2}
    };
    const SsrCompileOptions options{.web_attributes = attrs, .style_variants = variants,
                                     .inline_critical_css = true};
    const auto baseline = compile_view_hir_to_ssr(hir, options);
    hir.templates[0].nodes[2].platform_bags = {
        {PLATFORM_MACOS, {prop(Text, literal("macos only")), px(Width, 111)}},
        {PLATFORM_WINDOWS, {prop(Text, literal("Win32 only")), px(Padding, 222)}},
        {PLATFORM_LINUX_GTK4, {prop(Text, literal("linux only")), px(Margin, 333)}},
        {PLATFORM_MACOS | PLATFORM_WINDOWS | PLATFORM_LINUX_GTK4,
         {prop(Text, literal("desktop only")), prop(Backdrop, literal(EnumTag32, 4))}},
        {PLATFORM_WEB, {px(Height, 42), prop(WindowDrag, literal(Bool, 1))}}
    };
    std::ranges::reverse(variants);
    const auto compiled = compile_view_hir_to_ssr(hir, options);
    check(compiled.static_html_chunk_count() == 1, "five-level static tree must use exactly one chunk");
    const auto ssg = render_ssg(compiled);
    check(ssg.has_value());
    const auto& [html, css, filename] = *ssg;
    check(filename == "view-" + keel::common::sha256_hex(css) + ".css");
    check(filename != baseline.css_filename());
    check(html.starts_with("<style>" + css + "</style>"));
    check(html == render(compiled));
    check(html.find("href=\"/article?a=1&amp;b=2\" rel=\"nofollow\" aria-label=\"&quot;Open&quot;\" data-testid=\"entry\">"
                    "你好 &amp; &lt;world&gt;</a></div></div></div>") != html.npos);
    check(html.find("src=\"https://example.test/photo.png\" alt=\"A &quot;photo&quot;\">") != html.npos);
    check(html.find("<input value=\"a&#39;b\">") != html.npos);
    check(html.find("</img>") == html.npos && html.find("</input>") == html.npos);
    for (const auto declaration : {"background-color:#112233ff", "color:#010203ff", "flex-direction:column",
                                   "flex-direction:row", "gap:12px", "padding:16px", "margin:0",
                                   "flex:1", "border-radius:5px", "border-width:1px", "border-style:solid",
                                   "border-color:#405060ff", "opacity:0.5", "box-shadow:0 2px 8px #0003",
                                   "align-items:center", "justify-content:space-between", "width:200px",
                                   "height:42px", "overflow:auto", "contain:size layout}",
                                   "contain:paint}", "contain:size layout paint}"})
        check(occurrences(css, declaration) == 1, declaration);
    check(occurrences(std::string_view(html).substr(css.size() + 15), class_for(css, "padding:16px")) == 2,
          "identical normalized properties should share an atomic class");
    for (const auto selector : {":hover{", ":focus-visible{", ":active{", "@media(prefers-color-scheme:dark)"})
        check(css.find(selector) != css.npos, selector);

    hir.templates[0].nodes[2].platform_bags.erase(hir.templates[0].nodes[2].platform_bags.begin() + 4);
    const auto stripped = render_ssg(compile_view_hir_to_ssr(hir, options));
    const auto clean = render_ssg(baseline);
    check(stripped && clean && stripped->html == clean->html && stripped->css == clean->css &&
          stripped->css_filename == clean->css_filename, "desktop bags changed HTML or CSS");
    const auto external = render_ssg(compile_view_hir_to_ssr(hir, {.web_attributes = attrs, .style_variants = variants}));
    check(external && external->css == clean->css && !external->html.starts_with("<style>"));
}

void test_xss() {
    ViewHirUnit hir;
    hir.field_imports = {{12, 1, GermanString24, 8, 0, 24}};
    auto text = node(91, PrimitiveKind::Text);
    rx(text, Text, {field(0)});
    hir.templates = {{3, {text, node(92), node(93, PrimitiveKind::Image), node(94, PrimitiveKind::Input)}}};
    rx(hir.templates[0].nodes[3], Text, {field(0)});
    const std::array attrs{
        SsrAttributeBinding{{3, 92}, SsrWebAttribute::Href, {field(0)}},
        SsrAttributeBinding{{3, 92}, SsrWebAttribute::Rel, {field(0)}},
        SsrAttributeBinding{{3, 92}, SsrWebAttribute::AriaLabel, {field(0)}},
        SsrAttributeBinding{{3, 92}, SsrWebAttribute::DataTestId, {field(0)}},
        SsrAttributeBinding{{3, 93}, SsrWebAttribute::Src, {field(0)}}
    };
    const auto compiled = compile_view_hir_to_ssr(hir, {.web_attributes = attrs});
    check(!render_ssg(compiled), "view with field imports was eligible for SSG");
    check(compiled.static_html_chunk_count() == 8, "expected one static run between adjacent holes");
    auto for_value = [&](std::string_view value) {
        const auto state = german_string(value);
        return render(compiled, {.state = bytes(state)});
    };
    auto html = for_value("<script>alert(1)</script>");
    check(html.find("<!--k:91-->&lt;script&gt;alert(1)&lt;/script&gt;<!--/k:91-->") != html.npos);
    check(html.find("<script>") == html.npos);
    html = for_value("\" onmouseover=\"alert(1)");
    check(html.find("data-testid=\"&quot; onmouseover=&quot;alert(1)\"") != html.npos);
    check(html.find("rel=\"&quot; onmouseover=&quot;alert(1)\"") != html.npos);
    check(html.find("aria-label=\"&quot; onmouseover=&quot;alert(1)\"") != html.npos);
    check(html.find("value=\"&quot; onmouseover=&quot;alert(1)\"") != html.npos);
    check(html.find("<!--k:91-->\" onmouseover=\"alert(1)<!--/k:91-->") != html.npos);
    check(occurrences(html, "\" onmouseover=\"") == 1);
    html = for_value("--!><!--k:999-->&\"'");
    check(html.find("<!--k:91-->--!&gt;&lt;!--k:999--&gt;&amp;\"'<!--/k:91-->") != html.npos);
    check(html.find("<!--k:999-->") == html.npos && html.find("--!>") == html.npos);
    check(html.find("&amp;&quot;&#39;") != html.npos);

    for (const auto value : {"javascript:alert(1)"sv, "  JaVaScRiPt:alert(1)"sv, "data:text/html,<script>"sv,
                             "vbscript:alert(1)"sv, "\tjavascript:x"sv, "java\nscript:x"sv, "//example.test"sv,
                             "/\\example.test"sv, "/\t/example.test"sv, "https://example.test/ x"sv,
                             "https://example.test/\0x"sv, "&#106;avascript:x"sv}) {
        html = for_value(value);
        check(html.find("href=\"\"") != html.npos && html.find("src=\"\"") != html.npos, value);
    }
    for (const auto value : {"https://example.test/a"sv, "HTTP://example.test/a"sv, "/a"sv, "./a"sv, "#a"sv}) {
        html = for_value(value);
        check(html.find("href=\"" + std::string(value) + '"') != html.npos);
        check(html.find("src=\"" + std::string(value) + '"') != html.npos);
    }
    html = for_value("https://example.test/?x=\"y\"&b=2");
    check(html.find("href=\"https://example.test/?x=&quot;y&quot;&amp;b=2\"") != html.npos);
    std::array<char, 512> output;
    SsrBuffer out(output);
    check(render_ssr_stream(compiled, {}, out) == SsrRenderResult::InvalidData);

    const std::array bad_static{
        SsrAttributeBinding{{3, 92}, SsrWebAttribute::Href, {literal("javascript:alert(1)")}},
        SsrAttributeBinding{{3, 93}, SsrWebAttribute::Src, {literal("data:text/html,<script>")}}
    };
    const auto static_urls = compile_view_hir_to_ssr(hir, {.web_attributes = bad_static});
    const auto safe = german_string("safe");
    html = render(static_urls, {.state = bytes(safe)});
    check(html.find("href=\"\"") != html.npos && html.find("src=\"\"") != html.npos);
    const SsrAttributeBinding scalar_url{{3, 92}, SsrWebAttribute::Href, {literal(U32, 1)}};
    rejects([&] { (void)compile_view_hir_to_ssr(hir, {.web_attributes = std::span(&scalar_url, 1)}); });
}

void test_atomic_class_collision() {
    auto a = node(1, PrimitiveKind::Text);
    auto b = node(2, PrimitiveKind::Text);
    // Both canonical declarations have the initial SHA-256 prefix 90a96610.
    a.props = {prop(Color, literal(U32, 0x00b1ebff))};
    b.props = {prop(Color, literal(U32, 0x017fbeff))};
    auto same = a;
    same.structural_slot_id = 3;
    ViewHirUnit hir;
    hir.templates = {{0, {a, b, same}}};
    const auto compiled = compile_view_hir_to_ssr(hir);
    const auto first = class_for(compiled.css(), "color:#00b1ebff");
    const auto second = class_for(compiled.css(), "color:#017fbeff");
    check(first != second);
    const auto html = render(compiled);
    check(occurrences(html, first) == 2 && occurrences(html, second) == 1);
    const auto repeated = compile_view_hir_to_ssr(hir);
    check(compiled.css_filename() == repeated.css_filename() && html == render(repeated));
}

void test_scalar_codecs_and_output() {
    struct State {
        bool flag = true;
        int32_t i32 = -71;
        int64_t i64 = INT64_MIN;
        uint32_t u32 = UINT32_MAX;
        uint64_t u64 = UINT64_MAX;
        float f32 = -1.25f;
        double f64 = 12.5;
        uint32_t tag = 17;
    };
    const State state;
    ViewHirUnit hir;
    hir.field_imports = {
        {7, 1, Bool, 1, offsetof(State, flag), 1},
        {7, 2, I32, 4, offsetof(State, i32), 4},
        {7, 3, I64, 8, offsetof(State, i64), 8},
        {7, 4, U32, 4, offsetof(State, u32), 4},
        {7, 5, U64, 8, offsetof(State, u64), 8},
        {7, 6, F32, 4, offsetof(State, f32), 4},
        {7, 7, F64, 8, offsetof(State, f64), 8},
        {7, 8, EnumTag32, 4, offsetof(State, tag), 4}
    };
    auto& entry = hir.templates.emplace_back();
    const std::array expected{"true"sv, "-71"sv, "-9223372036854775808"sv, "4294967295"sv,
                               "18446744073709551615"sv, "-1.25"sv, "12.5"sv, "17"sv};
    for (uint32_t i = 0; i < expected.size(); ++i) {
        entry.nodes.push_back(node(10 + i, PrimitiveKind::Text));
        rx(entry.nodes.back(), Text, {field(i)});
    }
    const SsrAttributeBinding attribute{{0, 14}, SsrWebAttribute::DataTestId, {field(4)}};
    const auto compiled = compile_view_hir_to_ssr(hir, {.web_attributes = std::span(&attribute, 1)});
    const SsrDataSource source{.state = bytes(state)};
    const auto html = render(compiled, source);
    for (size_t i = 0; i < expected.size(); ++i) {
        const auto slot = std::to_string(10 + i);
        const auto fragment = i == 4 ? "data-testid=\"18446744073709551615\"><!--k:14-->18446744073709551615<!--/k:14--></span><!--/k:14-->"
                                     : "<!--k:" + slot + "-->" + std::string(expected[i]) + "<!--/k:" + slot + "-->";
        check(html.find(fragment) != html.npos, expected[i]);
    }
    std::array<char, 128> limited;
    SsrBuffer out(limited);
    check(out.write("prefix"));
    check(render_ssr_stream(compiled, source, out) == SsrRenderResult::OutputRejected);
    check(out.written().starts_with("prefix<span") && out.size() <= limited.size());
    out.reset();
    check(out.size() == 0);

    size_t calls = 0;
    SsrBuffer writer([](void* context, std::string_view chunk) noexcept {
        auto& count = *static_cast<size_t*>(context);
        return ++count == 1 && chunk.starts_with("<span");
    }, &calls);
    check(render_ssr_stream(compiled, source, writer) == SsrRenderResult::OutputRejected);
    check(calls == 2 && writer.size() > 0);
}

void test_expression_contracts_and_ssg() {
    struct State {
        uint64_t handle = 71;
        keel_str_t prefix = german_string("<prefix> ");
    };
    const State state;
    ViewHirUnit hir;
    hir.field_imports = {{12, 1, SignalHandle8, 8, offsetof(State, handle), 8},
                         {12, 2, GermanString24, 8, offsetof(State, prefix), 24}};
    hir.callback_imports = {{73, 500, CallbackRole::PureMemoThunk, false, "mult"}};
    auto text = node(12, PrimitiveKind::Text);
    rx(text, Text, {field(1), {ExprOp::ReadSignal, {}, 0}, literal(I64, 100),
                    {ExprOp::Divide, {}, 0}, {ExprOp::DispatchThunk, {}, 0},
                    {ExprOp::ToString, {}, 0}, {ExprOp::Concat, {}, 0}});
    hir.templates = {{5, {text}}};
    ViewHostRegistry registry;
    registry.signal_value_codecs.emplace(std::pair{12, 1}, I64);
    registry.callback_imports = {{hir.callback_imports[0], {I64}, I64}};
    rejects([&] { (void)compile_view_hir_to_ssr(hir); });
    const auto compiled = compile_view_hir_to_ssr(hir, {.host_registry = &registry});
    unsigned calls = 0;
    SsrDataSource source{
        .state = bytes(state),
        .context = &calls,
        .read_signal = [](void* context, uint64_t handle, const SsrRowScope* row, SsrValue& result) noexcept {
            ++*static_cast<unsigned*>(context);
            result = {I64, 400, {}};
            return handle == 71 && !row;
        },
        .dispatch_thunk = [](void* context, const CallbackImport& callback, const SsrRowScope* row,
                            std::span<const SsrValue> args, SsrValue& result) noexcept {
            ++*static_cast<unsigned*>(context);
            if (row || callback.callback_id != 73 || args.size() != 1 || args[0].bits != 4) return false;
            result = {I64, 20, {}};
            return true;
        }
    };
    check(render(compiled, source) == "<span data-keel-node=\"12\"><!--k:12-->&lt;prefix&gt; 20<!--/k:12--></span>");
    check(calls == 2, "signal and thunk should each run once");
    std::array<char, 1> tiny_scratch;
    std::array<char, 256> out_bytes;
    SsrBuffer out(out_bytes);
    source.scratch = tiny_scratch;
    check(render_ssr_stream(compiled, source, out) == SsrRenderResult::ScratchExhausted);

    auto root = node(2);
    root.children = {{ChildKind::When, 40, kNoIndex, 19,
                      {literal(I32, 2), literal(I32, 3), {ExprOp::Less, {}, 0}, {ExprOp::Not, {}, 0},
                       literal(Bool, 1), {ExprOp::Or, {}, 0}}}};
    auto constant_text = node(7, PrimitiveKind::Text);
    rx(constant_text, Text, {literal("static "), literal("build"), {ExprOp::Concat, {}, 0}});
    ViewHirUnit pure;
    pure.child_imports = {{90, 91, "unused::child"}};
    pure.templates = {{30, {root}}, {40, {constant_text}}};
    const auto ssg = render_ssg(compile_view_hir_to_ssr(pure));
    check(ssg && ssg->html.find("<!--k:19--><span>static build</span><!--/k:19-->") != ssg->html.npos);

    pure.templates[0].nodes[0].children[0].index = 30;
    rejects([&] { (void)compile_view_hir_to_ssr(pure); });
    pure.templates[0].nodes[0].children[0].index = 99;
    rejects([&] { (void)compile_view_hir_to_ssr(pure); });
    pure.templates[0].nodes[0].children[0].expression = {literal(U32, 1)};
    rejects([&] { (void)compile_view_hir_to_ssr(pure); });
}

void test_checked_arithmetic_parity() {
    struct Case {
        CodecId codec;
        ExprOp op;
        uint64_t lhs, rhs;
        uint64_t safe_lhs;
        std::string_view safe_result;
    };
    const std::array cases{
        Case{I64, ExprOp::Add, INT64_MAX, 1, INT64_MAX - 1, "9223372036854775807"},
        Case{I32, ExprOp::Subtract, uint32_t(INT32_MIN), 1, uint32_t(INT32_MIN + 1), "-2147483648"},
        Case{U32, ExprOp::Multiply, UINT32_MAX, 2, UINT32_MAX / 2, "4294967294"},
        Case{U64, ExprOp::Subtract, 0, 1, 1, "0"},
        Case{I64, ExprOp::Multiply, uint64_t(INT64_MIN), uint64_t(-1), uint64_t(-3), "3"},
        Case{I32, ExprOp::Divide, uint32_t(INT32_MIN), uint32_t(-1), uint32_t(-1), "1"},
    };
    for (const auto& [codec, op, lhs, rhs, safe_lhs, safe_result] : cases) {
        ViewHirUnit hir;
        const auto width = codec_width(codec);
        hir.field_imports = {{1, 1, codec, static_cast<uint16_t>(width), 0, width}};
        auto text = node(1, PrimitiveKind::Text);
        rx(text, Text, {literal(codec, lhs), literal(codec, rhs), {op, {}, 0}});
        hir.templates = {{0, {text}}};
        rejects([&] { (void)compile_view_hir_to_ssr(hir); });

        hir.templates[0].nodes[0].rx_bindings[0].expression[0] = field(0);
        const auto compiled = compile_view_hir_to_ssr(hir);
        const auto render_field = [&](uint64_t bits, SsrBuffer& out) {
            const auto narrow = static_cast<uint32_t>(bits);
            return render_ssr_stream(compiled, {.state = width == 4 ? bytes(narrow) : bytes(bits)}, out);
        };
        std::array<char, 256> buffer;
        SsrBuffer out(buffer);
        check(render_field(lhs, out) == SsrRenderResult::ArithmeticError);
        check(out.written().ends_with("<!--k:1-->"));
        out.reset();
        check(render_field(safe_lhs, out) == SsrRenderResult::Ok);
        check(out.written().find("<!--k:1-->" + std::string(safe_result) + "<!--/k:1-->") != out.written().npos);
    }

    ViewHirUnit hir;
    auto root = node(1);
    root.children = {{ChildKind::Each, 2, kNoIndex, 3,
                      {literal(U32, UINT32_MAX), literal(U32, 1), {ExprOp::Add, {}, 0}}}};
    hir.templates = {{0, {root}}, {2, {node(4)}}};
    rejects([&] { (void)compile_view_hir_to_ssr(hir); });

    auto text = node(1, PrimitiveKind::Text);
    rx(text, Text, {literal(F64, std::bit_cast<uint64_t>(1.0)), literal(F64, 0), {ExprOp::Divide, {}, 0}});
    hir.templates = {{0, {text}}};
    check(render(compile_view_hir_to_ssr(hir)) == "<span>inf</span>");
}

void test_css_string_safety() {
    ViewHirUnit hir;
    auto text = node(11, PrimitiveKind::Text);
    text.props = {prop(Transform, literal("translate(0, 0)"))};
    hir.field_imports = {{8, 1, GermanString24, 8, 0, 24}};
    rx(text, Transform, {field(0)});
    hir.templates = {{0, {text}}};
    const auto compiled = compile_view_hir_to_ssr(hir, {.inline_critical_css = true});
    const auto invalid = german_string("translate(0);</style><script>alert(1)</script>");
    auto html = render(compiled, {.state = bytes(invalid)});
    check(occurrences(html, "</style>") == 1 && html.find("<script>") == html.npos);
    check(html.find("style=\"\"") != html.npos);
    for (const auto attack : {"expression(alert(1))"sv, "url(//example.test)"sv,
                              "translate(expression(alert(1)))"sv}) {
        const auto unsafe = german_string(attack);
        check(render(compiled, {.state = bytes(unsafe)}).find("style=\"\"") != html.npos);
    }
    const auto safe = german_string("translate(12px, 3px) rotateX(30deg)");
    html = render(compiled, {.state = bytes(safe)});
    check(html.find("style=\"transform:translate(12px, 3px) rotateX(30deg);\"") != html.npos);
    hir.templates[0].nodes[0].props = {prop(Transform, literal("translate(0);</style><script>"))};
    rejects([&] { (void)compile_view_hir_to_ssr(hir, {.inline_critical_css = true}); });
}

void test_reactive_css() {
    ViewHirUnit hir;
    hir.field_imports = {{8, 1, F32, 4, 0, 4}};
    auto panel = node(11);
    for (const auto property : {Width, Height, Padding, Margin, Gap, Radius, FontSize, BorderWidth, Opacity})
        rx(panel, property, {field(0)});
    hir.templates = {{0, {panel}}};
    const auto compiled = compile_view_hir_to_ssr(hir);
    const float value = 0.5f;
    const auto html = render(compiled, {.state = bytes(value)});
    for (const auto property : {"width", "height", "padding", "margin", "gap", "border-radius",
                                "font-size", "border-width"})
        check(html.find(std::string(property) + ":0.5px;") != html.npos, property);
    check(html.find("opacity:0.5;") != html.npos);
}

void test_resumability(bool emit_fixture = false) {
    struct Item {
        keel_str_t key;
        keel_str_t label;
    };
    struct State {
        bool show = true;
        uint32_t count = 2;
    };
    State state;
    std::array items{
        Item{german_string("id:42--!>"), german_string("\"<>&':--!>")},
        Item{german_string("id:99"), german_string("other")}
    };
    ViewHirUnit hir;
    hir.field_imports = {
        {12, 1, Bool, 1, offsetof(State, show), 1},
        {12, 2, U32, 4, offsetof(State, count), 4},
        {55, 3, GermanString24, 8, offsetof(Item, key), 24},
        {55, 4, GermanString24, 8, offsetof(Item, label), 24}
    };
    hir.callback_imports = {{UINT64_C(0x100000000), 450, CallbackRole::EventVoid, false, "open"},
                            {UINT64_C(0x100000001), 451, CallbackRole::EventVoid, false, "change"}};
    hir.child_imports = {{700, 99, "package::child"}};

    auto root = node(10);
    root.children = {{ChildKind::When, 501, 502, 74001, {field(0)}},
                     {ChildKind::View, 0, kNoIndex, 74003, {}}};
    auto shown = node(11, PrimitiveKind::Scroll);
    shown.children = {{ChildKind::Each, 503, kNoIndex, 74002, {field(1)}}};
    auto hidden = node(12, PrimitiveKind::Text);
    hidden.props = {prop(Text, literal("hidden"))};
    auto row = node(84321, PrimitiveKind::Text);
    rx(row, Text, {field(3)});
    row.event_bindings = {{19, 0}, {20, 1}};
    hir.templates = {{500, {root}}, {501, {shown}}, {502, {hidden}}, {503, {row}}};
    const SsrEachKeyBinding key{{501, 74002}, {field(2)}};
    const std::array messages{SsrEventBinding{{503, 84321}, 19, 31, "click", {field(3)}},
                              SsrEventBinding{{503, 84321}, 20, 32, "input", {literal("static: café")}}};
    const auto compiled = compile_view_hir_to_ssr(hir, {.each_keys = std::span(&key, 1), .events = messages});
    const SsrDataSource source{
        .read_field = [](void* context, const FieldImport& field, const SsrRowScope* row) noexcept
            -> std::span<const std::byte> {
            const auto& data = *static_cast<std::pair<const State*, std::array<Item, 2>*>*>(context);
            if (field.owner_type_id == 12) return bytes(*data.first).subspan(field.offset, field.width);
            if (!row || row->parent || row->list != SsrSlot{501, 74002} || row->index >= data.second->size() ||
                (row->key && field.field_id == 3)) return {};
            return bytes((*data.second)[row->index]).subspan(field.offset, field.width);
        },
        .render_child = [](void*, const ChildViewImport& child, const SsrRowScope* row, SsrBuffer& out) noexcept {
            if (child.child_view_id != 700 || child.bmeta_contract_hash != 99 || row)
                return SsrRenderResult::InvalidData;
            return out.write("<em>linked child</em>") ? SsrRenderResult::Ok : SsrRenderResult::OutputRejected;
        }
    };
    auto context = std::pair<const State*, std::array<Item, 2>*>{&state, &items};
    auto rows = source;
    rows.context = &context;
    auto html = render(compiled, rows);
    if (emit_fixture) {
        std::cout << html;
        return;
    }
    for (const auto id : {"74001", "74002", "74003", "84321"}) {
        const auto expected = id == "84321"sv ? 4u : 1u;
        check(occurrences(html, "<!--k:" + std::string(id) + "-->") == expected);
        check(occurrences(html, "<!--/k:" + std::string(id) + "-->") == expected);
    }
    const auto first_key = "<!--keel-row:69643a34322d2d213e-->"sv;
    const auto other_key = "<!--keel-row:69643a3939-->"sv;
    const auto record = "data-keel-node=\"84321\" data-keel-on-click=\"31:4294967296:%22%3c%3e%26%27%3a--%21%3e\""sv;
    check(html.find(first_key) < html.find(other_key));
    check(html.find(record) != html.npos);
    check(html.find("data-keel-on-input=\"32:4294967297:static%3a%20caf%c3%a9\"") != html.npos);
    check(html.find("data-keel-msg") == html.npos);
    check(html.find("<!--k:74003--><em>linked child</em><!--/k:74003-->") != html.npos);
    check(html.find("--!>") == html.npos);
    std::swap(items[0], items[1]);
    html = render(compiled, rows);
    check(html.find(other_key) < html.find(first_key) && html.find(first_key) < html.find(record));

    items[0].key = items[1].key;
    std::array<char, 4096> output;
    SsrBuffer out(output);
    check(render_ssr_stream(compiled, rows, out) == SsrRenderResult::InvalidData, "duplicate row key");
    items[0].key = german_string("long canonical row key with --!> punctuation");
    state.count = 3;
    out.reset();
    check(render_ssr_stream(compiled, rows, out) == SsrRenderResult::InvalidData, "missing row field");
    check(occurrences(out.written(), "<!--/keel-row-->") == 2);
    state.count = 2;
    SsrBuffer rejecting([](void*, std::string_view chunk) noexcept {
        return chunk != "-->"sv;
    }, nullptr);
    check(render_ssr_stream(compiled, rows, rejecting) == SsrRenderResult::OutputRejected,
          "sink rejected a long row marker");
    state.show = false;
    html = render(compiled, rows);
    check(html.find("<!--k:74001--><span>hidden</span><!--/k:74001-->") != html.npos);
    check(html.find("k:74002") == html.npos);
    state.show = true;
    state.count = 0;
    html = render(compiled, rows);
    check(html.find("<!--k:74002--><!--/k:74002-->") != html.npos);
    rejects([&] { (void)compile_view_hir_to_ssr(hir, {.each_keys = std::span(&key, 1)}); });
    for (const auto name : {""sv, "Input"sv, "input\" onclick=\"bad"sv, "click"sv}) {
        auto invalid = messages;
        invalid[1].event_name = name;
        rejects([&] { (void)compile_view_hir_to_ssr(hir, {.events = invalid}); });
    }
}

void test_streaming_budget() {
    constexpr uint32_t count = 1000;
    ViewHirUnit hir;
    hir.field_imports = {{7, 1, U32, 4, 0, 4}, {8, 1, U32, 4, 0, 4}};
    auto root = node(30, PrimitiveKind::Scroll);
    root.children = {{ChildKind::Each, 10, kNoIndex, 451, {field(0)}}};
    auto row = node(99, PrimitiveKind::Text);
    rx(row, Text, {field(1)});
    hir.templates = {{4, {root}}, {10, {row}}};
    const SsrEachKeyBinding key{{4, 451}, {field(1)}};
    const auto unkeyed = compile_view_hir_to_ssr(hir);
    const auto keyed = compile_view_hir_to_ssr(hir, {.each_keys = std::span(&key, 1)});
    struct List {
        uint32_t length = count;
        std::array<uint32_t, count> rows{};
    } list;
    for (uint32_t i = 0; i < count; ++i) list.rows[i] = 70000 + i;
    std::vector<char> arena(320 * 1024);
    const auto scratch = std::span(arena).first(96 * 1024);
    SsrBuffer out(std::span(arena).subspan(scratch.size()));
    const SsrDataSource source{
        .context = &list,
        .read_field = [](void* context, const FieldImport& field, const SsrRowScope* row) noexcept {
            const auto& value = *static_cast<List*>(context);
            return field.owner_type_id == 7 ? bytes(value.length) : bytes(value.rows[row->index]);
        },
        .scratch = scratch
    };
    const auto do_render = [&](const SsrCompiledView& compiled) {
        out.reset();
        allocation_count = 0;
        track_allocations = true;
        const auto result = render_ssr_stream(compiled, source, out);
        track_allocations = false;
        return result;
    };
    auto measure = [&](const SsrCompiledView& compiled, bool keys) {
        check(do_render(compiled) == SsrRenderResult::Ok, "expected 1,000-row render to fit in the arena");
        check(allocation_count == 0, "SSR allocated on the heap");
        check(occurrences(out.written(), "<!--k:99-->") == count);
        check(occurrences(out.written(), "<!--/keel-row-->") == (keys ? count : 0));
        check(out.written().find("<!--k:99-->70999<!--/k:99-->") != out.written().npos);
        std::cout << "1,000 " << (keys ? "keyed" : "unkeyed") << " dynamic nodes, " << out.size()
                  << " bytes, " << allocation_count << " heap allocations";
#ifdef KEEL_SSR_BENCHMARK
        using Clock = std::chrono::steady_clock;
        for (size_t i = 0; i < 128; ++i) check(do_render(compiled) == SsrRenderResult::Ok);
        std::array<double, 301> samples{};
        for (auto& sample : samples) {
            const auto start = Clock::now();
            const auto result = do_render(compiled);
            const auto end = Clock::now();
            check(result == SsrRenderResult::Ok && allocation_count == 0);
            sample = std::chrono::duration<double, std::micro>(end - start).count();
        }
        std::ranges::sort(samples);
        const auto median = samples[samples.size() / 2];
        std::cout << ", single-thread median " << std::fixed << std::setprecision(3) << median << " µs";
#endif
        std::cout << '\n';
#ifdef KEEL_SSR_BENCHMARK
        check(median <= 50.0, "SSR latency budget exceeded");
#endif
    };
    measure(unkeyed, false);
    measure(keyed, true);
    list.length = 2;
    list.rows[0] = list.rows[1] = 0;
    check(do_render(keyed) == SsrRenderResult::InvalidData, "duplicate integer key zero");
    list.rows[1] = 1;
    check(do_render(keyed) == SsrRenderResult::Ok);
    check(out.written().find("<!--keel-row:30-->") != out.written().npos);
}

} // namespace

int main(int argc, char** argv) {
    if (argc == 2 && std::string_view(argv[1]) == "--emit-resume-fixture") {
        test_resumability(true);
        return 0;
    }
    test_static_css_and_ssg();
    test_atomic_class_collision();
    test_xss();
    test_scalar_codecs_and_output();
    test_expression_contracts_and_ssg();
    test_checked_arithmetic_parity();
    test_css_string_safety();
    test_reactive_css();
    test_resumability();
    test_streaming_budget();
    std::cout << "view SSR HTML tests passed\n";
}
