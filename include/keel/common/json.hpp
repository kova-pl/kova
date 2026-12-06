#pragma once

#include <cerrno>
#include <cfenv>
#include <charconv>
#include <cmath>
#include <cctype>
#include <cstdlib>
#include <limits>
#include <locale.h>
#include <map>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <type_traits>
#include <utility>
#include <variant>
#include <vector>

#if defined(__APPLE__)
#include <xlocale.h>
#endif

namespace keel::sema {

namespace json_detail {

inline bool is_digit(char ch) { return ch >= '0' && ch <= '9'; }

inline bool valid_number(std::string_view text) {
    size_t pos = 0;
    if (pos < text.size() && text[pos] == '-') ++pos;
    if (pos == text.size()) return false;
    if (text[pos] == '0') {
        ++pos;
    } else if (text[pos] >= '1' && text[pos] <= '9') {
        do { ++pos; } while (pos < text.size() && is_digit(text[pos]));
    } else {
        return false;
    }
    if (pos < text.size() && text[pos] == '.') {
        ++pos;
        if (pos == text.size() || !is_digit(text[pos])) return false;
        do { ++pos; } while (pos < text.size() && is_digit(text[pos]));
    }
    if (pos < text.size() && (text[pos] == 'e' || text[pos] == 'E')) {
        ++pos;
        if (pos < text.size() && (text[pos] == '+' || text[pos] == '-')) ++pos;
        if (pos == text.size() || !is_digit(text[pos])) return false;
        do { ++pos; } while (pos < text.size() && is_digit(text[pos]));
    }
    return pos == text.size();
}

#if defined(_WIN32)
using numeric_locale = _locale_t;

inline numeric_locale create_numeric_locale() { return ::_create_locale(LC_NUMERIC, "C"); }

inline void release_numeric_locale(numeric_locale locale) { ::_free_locale(locale); }
#else
using numeric_locale = locale_t;

inline numeric_locale create_numeric_locale() { return ::newlocale(LC_NUMERIC_MASK, "C", nullptr); }

inline void release_numeric_locale(numeric_locale locale) { ::freelocale(locale); }
#endif

template<class T> T convert_floating(const char* text, char** end, numeric_locale locale) {
#if defined(_WIN32)
    if constexpr (std::is_same_v<T, float>) return ::_strtof_l(text, end, locale);
    if constexpr (std::is_same_v<T, double>) return ::_strtod_l(text, end, locale);
    return ::_strtold_l(text, end, locale);
#else
    if constexpr (std::is_same_v<T, float>) return ::strtof_l(text, end, locale);
    if constexpr (std::is_same_v<T, double>) return ::strtod_l(text, end, locale);
    return ::strtold_l(text, end, locale);
#endif
}

template<class T> std::optional<T> parse_floating(std::string_view text) {
    if (!valid_number(text)) return {};
    std::string owned(text);
    const int rounding = std::fegetround();
    if (rounding < 0) return {};
    const auto locale = create_numeric_locale();
    if (!locale) return {};
    if (rounding != FE_TONEAREST && std::fesetround(FE_TONEAREST) != 0) {
        release_numeric_locale(locale);
        return {};
    }
    const auto begin = owned.c_str();
    char* end = nullptr;
    errno = 0;
    const T result = convert_floating<T>(begin, &end, locale);
    const int conversion_error = errno;
    const bool restored = rounding == FE_TONEAREST || std::fesetround(rounding) == 0;
    release_numeric_locale(locale);
    if (!restored || end == begin || end != begin + owned.size() ||
        !std::isfinite(result) || result < std::numeric_limits<T>::lowest() ||
        result > std::numeric_limits<T>::max())
        return {};
    // Underflow can round to a subnormal or to the smallest normal value.
    if (conversion_error == ERANGE &&
        (result == 0 || std::abs(result) > std::numeric_limits<T>::min()))
        return {};
    return result;
}

}  // namespace json_detail

struct Json {
    struct Number { std::string_view text; };
    using Object = std::map<std::string, Json, std::less<>>;
    using Array = std::vector<Json>;
    std::variant<std::monostate, bool, Number, std::string, Object, Array> value;
    std::string_view source;

    const Json& at(std::string_view key) const {
        if (const auto* object = std::get_if<Object>(&value)) {
            if (auto it = object->find(key); it != object->end()) return it->second;
        }
        static const Json empty;
        return empty;
    }

    std::string text(std::string fallback = {}) const {
        if (const auto* str = std::get_if<std::string>(&value)) return *str;
        return fallback;
    }

    bool flag() const {
        if (const auto* result = std::get_if<bool>(&value)) return *result;
        return false;
    }

    template<class T> std::optional<T> number() const {
        const auto* number = std::get_if<Number>(&value);
        if (!number) return {};
        if constexpr (std::is_floating_point_v<T>) {
            return json_detail::parse_floating<T>(number->text);
        } else {
            T result{};
            const auto begin = number->text.data();
            const auto end = begin + number->text.size();
            const auto parsed = std::from_chars(begin, end, result);
            if (parsed.ec == std::errc{} && parsed.ptr == end) return result;
            return {};
        }
    }

    const Array& items() const {
        if (const auto* array = std::get_if<Array>(&value)) return *array;
        static const Array empty;
        return empty;
    }
};

class JsonReader {
public:
    explicit JsonReader(std::string_view text) : text_(text) {}

    Json read() {
        auto root = value(0);
        if (!remaining().empty()) fail("trailing content");
        return root;
    }

private:
    std::string_view text_;
    size_t pos_ = 0;

    [[noreturn]] static void fail(std::string_view message) { throw std::runtime_error(std::string(message)); }

    std::string_view remaining() {
        while (pos_ < text_.size() && std::isspace(static_cast<unsigned char>(text_[pos_]))) ++pos_;
        return text_.substr(pos_);
    }

    bool take(char ch) {
        const auto rest = remaining();
        if (rest.empty() || rest.front() != ch) return false;
        ++pos_;
        return true;
    }

    void expect(char ch) {
        if (!take(ch)) fail(std::string("expected '") + ch + "'");
    }

    unsigned hex_codepoint() {
        if (pos_ + 4 > text_.size()) fail("short Unicode escape");
        const auto begin = text_.data() + pos_;
        unsigned code = 0;
        const auto parsed = std::from_chars(begin, begin + 4, code, 16);
        if (parsed.ec != std::errc{} || parsed.ptr != begin + 4) fail("invalid Unicode escape");
        pos_ += 4;
        return code;
    }

    void unicode(std::string& out) {
        auto code = hex_codepoint();
        if (code >= 0xd800 && code <= 0xdbff) {
            if (text_.substr(pos_, 2) != "\\u") fail("missing low surrogate");
            pos_ += 2;
            const auto low = hex_codepoint();
            if (low < 0xdc00 || low > 0xdfff) fail("invalid low surrogate");
            code = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
        } else if (code >= 0xdc00 && code <= 0xdfff) {
            fail("unpaired surrogate");
        }
        if (code < 0x80) {
            out += static_cast<char>(code);
            return;
        }
        const unsigned bytes = code < 0x800 ? 2 : code < 0x10000 ? 3 : 4;
        const unsigned first = (0xf00 >> bytes) & 0xff;
        out += static_cast<char>(first | (code >> (6 * (bytes - 1))));
        for (unsigned i = bytes - 1; i > 0; --i) out += static_cast<char>(0x80 | ((code >> (6 * (i - 1))) & 63));
    }

    std::string string() {
        expect('"');
        std::string result;
        while (pos_ < text_.size()) {
            const unsigned char ch = text_[pos_++];
            if (ch == '"') return result;
            if (ch < 32) fail("control character in string");
            if (ch != '\\') {
                result += static_cast<char>(ch);
                continue;
            }
            if (pos_ == text_.size()) fail("incomplete escape");
            switch (const char escape = text_[pos_++]) {
                case '"': case '\\': case '/': result += escape; break;
                case 'b': result += '\b'; break;
                case 'f': result += '\f'; break;
                case 'n': result += '\n'; break;
                case 'r': result += '\r'; break;
                case 't': result += '\t'; break;
                case 'u': unicode(result); break;
                default: fail("unknown escape");
            }
        }
        fail("unterminated string");
    }

    void digits() {
        const auto start = pos_;
        while (pos_ < text_.size() && std::isdigit(static_cast<unsigned char>(text_[pos_]))) ++pos_;
        if (start == pos_) fail("expected a digit");
    }

    Json value(unsigned depth) {
        const auto rest = remaining();
        if (rest.empty() || depth > 128) fail("missing value or excessive nesting");
        const auto start = pos_;
        Json result;
        if (rest.front() == '"') {
            result.value = string();
        } else if (take('{')) {
            Json::Object object;
            if (!take('}')) {
                do {
                    auto key = string();
                    expect(':');
                    if (!object.emplace(std::move(key), value(depth + 1)).second) fail("duplicate object key");
                } while (take(','));
                expect('}');
            }
            result.value = std::move(object);
        } else if (take('[')) {
            Json::Array array;
            if (!take(']')) {
                do { array.push_back(value(depth + 1)); } while (take(','));
                expect(']');
            }
            result.value = std::move(array);
        } else if (rest.starts_with("true")) {
            result.value = true;
            pos_ += 4;
        } else if (rest.starts_with("false")) {
            result.value = false;
            pos_ += 5;
        } else if (rest.starts_with("null")) {
            pos_ += 4;
        } else {
            auto next_is = [&](char ch) { return pos_ < text_.size() && text_[pos_] == ch; };
            if (next_is('-')) ++pos_;
            if (next_is('0')) ++pos_;
            else digits();
            if (next_is('.')) { ++pos_; digits(); }
            if (next_is('e') || next_is('E')) {
                ++pos_;
                if (next_is('+') || next_is('-')) ++pos_;
                digits();
            }
            result.value = Json::Number{text_.substr(start, pos_ - start)};
        }
        result.source = text_.substr(start, pos_ - start);
        return result;
    }
};

}  // namespace keel::sema

namespace keel::common {
using sema::Json;
using sema::JsonReader;
}  // namespace keel::common
