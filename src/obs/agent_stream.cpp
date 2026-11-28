#include "keel/obs/agent_stream.hpp"

#include <algorithm>
#include <cerrno>
#include <mutex>
#include <stdexcept>

#if defined(_WIN32)
#include <io.h>
#else
#include <pthread.h>
#include <signal.h>
#include <unistd.h>
#endif

namespace keel::obs {
namespace {

bool is_continuation(unsigned char byte) noexcept {
    return (byte & 0xc0) == 0x80;
}

size_t utf8_sequence_length(std::string_view text, size_t offset) noexcept {
    const auto first = static_cast<unsigned char>(text[offset]);
    if (first < 0x80) return 1;

    size_t length = 0;
    if (first >= 0xc2 && first <= 0xdf) {
        length = 2;
    } else if (first >= 0xe0 && first <= 0xef) {
        length = 3;
    } else if (first >= 0xf0 && first <= 0xf4) {
        length = 4;
    } else {
        return 0;
    }
    if (length > text.size() - offset) return 0;

    const auto second = static_cast<unsigned char>(text[offset + 1]);
    if (!is_continuation(second)) return 0;
    if ((first == 0xe0 && second < 0xa0) || (first == 0xed && second >= 0xa0) ||
        (first == 0xf0 && second < 0x90) || (first == 0xf4 && second >= 0x90))
        return 0;
    for (size_t i = 2; i < length; ++i) {
        if (!is_continuation(static_cast<unsigned char>(text[offset + i]))) return 0;
    }
    return length;
}

void append_escaped_utf8(std::string& out, std::string_view text) {
    constexpr std::string_view replacement = "\xef\xbf\xbd";
    for (size_t i = 0; i < text.size();) {
        const auto byte = static_cast<unsigned char>(text[i]);
        if (byte < 0x80) {
            switch (byte) {
                case '"': out += "\\\""; break;
                case '\\': out += "\\\\"; break;
                case '\b': out += "\\b"; break;
                case '\f': out += "\\f"; break;
                case '\n': out += "\\n"; break;
                case '\r': out += "\\r"; break;
                case '\t': out += "\\t"; break;
                default:
                    if (byte < 0x20) {
                        constexpr char hex[] = "0123456789abcdef";
                        out += "\\u00";
                        out += hex[byte >> 4];
                        out += hex[byte & 0x0f];
                    } else {
                        out += static_cast<char>(byte);
                    }
            }
            ++i;
            continue;
        }

        const auto length = utf8_sequence_length(text, i);
        if (length == 0) {
            out += replacement;
            ++i;
            continue;
        }
        out.append(text.substr(i, length));
        i += length;
    }
}

bool write_all(int fd, std::string_view bytes) noexcept {
#if !defined(_WIN32)
    sigset_t sigpipe;
    sigemptyset(&sigpipe);
    sigaddset(&sigpipe, SIGPIPE);
    struct RestoreSignalMask {
        sigset_t previous;

        ~RestoreSignalMask() {
            const int saved_errno = errno;
            pthread_sigmask(SIG_SETMASK, &previous, nullptr);
            errno = saved_errno;
        }
    };
    sigset_t previous;
    if (const int error = pthread_sigmask(SIG_BLOCK, &sigpipe, &previous)) {
        errno = error;
        return false;
    }
    const RestoreSignalMask restore{previous};
    sigset_t pending;
    if (sigpending(&pending) != 0) return false;
    const bool sigpipe_was_pending = sigismember(&pending, SIGPIPE) == 1;
#endif

    size_t offset = 0;
    while (offset < bytes.size()) {
#if defined(_WIN32)
        const auto remaining = std::min<size_t>(bytes.size() - offset, 0x7fffffff);
        const int written = ::_write(fd, bytes.data() + offset, static_cast<unsigned>(remaining));
#else
        ssize_t written = 0;
        do {
            written = ::write(fd, bytes.data() + offset, bytes.size() - offset);
        } while (written < 0 && errno == EINTR);
        if (written < 0 && errno == EPIPE && !sigpipe_was_pending) {
#if defined(__APPLE__)
            // Darwin only provides sigwait. Check first in case SIGPIPE is ignored.
            if (sigpending(&pending) == 0 && sigismember(&pending, SIGPIPE) == 1) {
                int signal = 0;
                (void)sigwait(&sigpipe, &signal);
            }
#else
            const timespec timeout{};
            while (sigtimedwait(&sigpipe, nullptr, &timeout) < 0 && errno == EINTR) {}
#endif
            errno = EPIPE;
        }
#endif
        if (written <= 0) return false;
        offset += static_cast<size_t>(written);
    }
    return true;
}

} // namespace

std::string json_escape(std::string_view text) {
    std::string result;
    result.reserve(text.size() + 8);
    append_escaped_utf8(result, text);
    return result;
}

std::string json_quote(std::string_view text) {
    std::string result;
    result.reserve(text.size() + 2);
    result.push_back('"');
    append_escaped_utf8(result, text);
    result.push_back('"');
    return result;
}

JsonValue JsonValue::null() {
    return {};
}

JsonValue JsonValue::boolean(bool value) {
    JsonValue result;
    result.kind_ = Kind::Boolean;
    result.boolean_ = value;
    return result;
}

JsonValue JsonValue::integer(uint64_t value) {
    JsonValue result;
    result.kind_ = Kind::Integer;
    result.integer_ = value;
    return result;
}

JsonValue JsonValue::string(std::string value) {
    JsonValue result;
    result.kind_ = Kind::String;
    result.string_ = std::move(value);
    return result;
}

JsonValue JsonValue::array(Array values) {
    JsonValue result;
    result.kind_ = Kind::Array;
    result.array_ = std::move(values);
    return result;
}

JsonValue JsonValue::object(Object members) {
    JsonValue result;
    result.kind_ = Kind::Object;
    result.object_ = std::move(members);
    return result;
}

const JsonValue::Object& JsonValue::members() const {
    if (kind_ != Kind::Object) throw std::logic_error("JSON value is not an object");
    return object_;
}

const JsonValue::Array& JsonValue::elements() const {
    if (kind_ != Kind::Array) throw std::logic_error("JSON value is not an array");
    return array_;
}

std::string JsonValue::serialize() const {
    switch (kind_) {
        case Kind::Null: return "null";
        case Kind::Boolean: return boolean_ ? "true" : "false";
        case Kind::Integer: return std::to_string(integer_);
        case Kind::String: return json_quote(string_);
        case Kind::Array: {
            std::string result = "[";
            for (size_t i = 0; i < array_.size(); ++i) {
                if (i != 0) result.push_back(',');
                result += array_[i].serialize();
            }
            result.push_back(']');
            return result;
        }
        case Kind::Object: {
            std::string result = "{";
            for (size_t i = 0; i < object_.size(); ++i) {
                if (i != 0) result.push_back(',');
                result += json_quote(object_[i].first);
                result.push_back(':');
                result += object_[i].second.serialize();
            }
            result.push_back('}');
            return result;
        }
    }
    return "null";
}

struct AgentStreamSink::Impl {
    explicit Impl(int descriptor) : fd(descriptor) {}
    explicit Impl(Callback line_callback) : callback(std::move(line_callback)) {}

    [[nodiscard]] bool enabled() const noexcept {
        return fd >= 0 || static_cast<bool>(callback);
    }

    std::mutex mutex;
    int fd = -1;
    Callback callback;
};

AgentStreamSink::AgentStreamSink(int fd) : impl_(std::make_shared<Impl>(fd)) {}

AgentStreamSink::AgentStreamSink(Callback callback)
    : impl_(std::make_shared<Impl>(std::move(callback))) {}

bool AgentStreamSink::enabled() const noexcept {
    return impl_ && impl_->enabled();
}

bool AgentStreamSink::emit(std::string_view event, const JsonValue& fields) {
    if (!enabled()) return false;
    if (fields.kind() != JsonValue::Kind::Object)
        throw std::invalid_argument("agent stream event fields must be a JSON object");

    std::string line;
    line.reserve(64 + event.size());
    line += "{\"event\":";
    line += json_quote(event);
    for (const auto& [name, value] : fields.members()) {
        line.push_back(',');
        line += json_quote(name);
        line.push_back(':');
        line += value.serialize();
    }
    line += "}\n";

    const std::lock_guard lock(impl_->mutex);
    if (impl_->callback) {
        impl_->callback(line);
        return true;
    }
    return write_all(impl_->fd, line);
}

bool AgentStreamSink::emit(std::string_view event) {
    return emit(event, JsonValue::object());
}

} // namespace keel::obs
