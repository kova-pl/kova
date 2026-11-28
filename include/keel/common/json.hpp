#pragma once

#include <charconv>
#include <cctype>
#include <map>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <variant>
#include <vector>

namespace keel::common {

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
        T result{};
        const auto begin = number->text.data();
        const auto end = begin + number->text.size();
        const auto parsed = std::from_chars(begin, end, result);
        if (parsed.ec == std::errc{} && parsed.ptr == end) return result;
        return {};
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

}  // namespace keel::common

namespace keel::sema {
using common::Json;
using common::JsonReader;
}  // namespace keel::sema
