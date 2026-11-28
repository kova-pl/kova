#pragma once

#include <cstdint>
#include <functional>
#include <memory>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace keel::obs {

// The escaped body of a JSON string (without surrounding quotes) and the
// complete quoted literal. Valid UTF-8 passes through; invalid bytes are
// replaced with U+FFFD so every emitted line remains RFC-8259 readable.
[[nodiscard]] std::string json_escape(std::string_view text);
[[nodiscard]] std::string json_quote(std::string_view text);

class JsonValue {
public:
    enum class Kind : uint8_t { Null, Boolean, Integer, String, Array, Object };
    using Array = std::vector<JsonValue>;
    using Object = std::vector<std::pair<std::string, JsonValue>>;

    JsonValue() = default;

    [[nodiscard]] static JsonValue null();
    [[nodiscard]] static JsonValue boolean(bool value);
    [[nodiscard]] static JsonValue integer(uint64_t value);
    [[nodiscard]] static JsonValue string(std::string value);
    [[nodiscard]] static JsonValue array(Array values = {});
    [[nodiscard]] static JsonValue object(Object members = {});

    [[nodiscard]] Kind kind() const noexcept { return kind_; }
    [[nodiscard]] const Object& members() const;
    [[nodiscard]] const Array& elements() const;
    [[nodiscard]] std::string serialize() const;

private:
    Kind kind_ = Kind::Null;
    bool boolean_ = false;
    uint64_t integer_ = 0;
    std::string string_;
    Array array_;
    Object object_;
};

// Writes one newline-terminated JSON object per event. Every call is
// serialized by an internal mutex, so concurrent emitters never interleave
// bytes. The fd is borrowed and remains owned by the caller. The callback form
// is intended for in-memory capture and receives the complete line.
class AgentStreamSink {
public:
    using Callback = std::function<void(std::string_view)>;

    explicit AgentStreamSink(int fd);
    explicit AgentStreamSink(Callback callback);

    [[nodiscard]] bool enabled() const noexcept;

    // The fields value must be a JSON object. The event name is emitted as the
    // first "event" member. Returns false when the sink is disabled or the fd
    // write fails.
    [[nodiscard]] bool emit(std::string_view event, const JsonValue& fields);
    [[nodiscard]] bool emit(std::string_view event);

private:
    struct Impl;
    std::shared_ptr<Impl> impl_;
};

} // namespace keel::obs
