#pragma once

#include "semantic_tooling.hpp"

#include "keel/driver/query_session.hpp"
#include "keel/frontend/formatter.hpp"
#include "keel/sema/json.hpp"

#include <filesystem>
#include <istream>

namespace keel::driver {

class LanguageServer {
public:
    LanguageServer(std::istream& input, std::ostream& output, SemanticQueryOptions options)
        : input_(input), output_(output), options_(std::move(options)) {}

    int run() {
        while (const auto frame = read_frame()) {
            sema::Json message;
            try {
                message = sema::JsonReader(*frame).read();
            } catch (const std::runtime_error&) {
                error("null", -32700, "Parse error");
                continue;
            }
            if (dispatch(message)) return shutdown_ ? 0 : 1;
        }
        return shutdown_ ? 0 : 1;
    }

private:
    using Json = sema::Json;

    struct Position {
        std::size_t line;
        std::size_t character;

        std::string json() const {
            return "{\"line\":" + std::to_string(line) + ",\"character\":" + std::to_string(character) + "}";
        }
    };

    struct Document {
        std::string uri;
        int64_t version;
    };

    std::istream& input_;
    std::ostream& output_;
    SemanticQueryOptions options_;
    SemanticQuerySession session_;
    ModuleLoader::Overlay overlay_;
    std::map<std::string, Document> documents_;
    bool initialized_ = false;
    bool shutdown_ = false;

    std::optional<std::string> read_frame() {
        std::optional<std::size_t> length;
        std::string line;
        std::size_t header_bytes = 0;
        while (std::getline(input_, line)) {
            header_bytes += line.size() + 1;
            if (header_bytes > 8192) return std::nullopt;
            if (line.ends_with('\r')) line.pop_back();
            if (line.empty()) break;
            const auto colon = line.find(':');
            if (colon == std::string::npos) return std::nullopt;
            auto name = line.substr(0, colon);
            for (auto& c : name) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
            if (name != "content-length") continue;
            if (length) return std::nullopt;
            const auto first = line.find_first_not_of(" \t", colon + 1);
            if (first == std::string::npos) return std::nullopt;
            const auto last = line.find_last_not_of(" \t") + 1;
            std::size_t size{};
            const auto parsed = std::from_chars(line.data() + first, line.data() + last, size);
            if (parsed.ec != std::errc{} || parsed.ptr != line.data() + last || size > 64 * 1024 * 1024)
                return std::nullopt;
            length = size;
        }
        if (!length || !input_) return std::nullopt;
        std::string content(*length, '\0');
        if (!input_.read(content.data(), static_cast<std::streamsize>(*length))) return std::nullopt;
        return content;
    }

    void send(std::string_view payload) {
        output_ << "Content-Length: " << payload.size() << "\r\n\r\n" << payload << std::flush;
    }

    void reply(std::string_view id, const std::string& result) {
        send("{\"jsonrpc\":\"2.0\",\"id\":" + std::string(id) + ",\"result\":" + result + "}");
    }

    void error(std::string_view id, int code, std::string_view message) {
        send("{\"jsonrpc\":\"2.0\",\"id\":" + std::string(id) + ",\"error\":{\"code\":" +
             std::to_string(code) + ",\"message\":" + json_string(message) + "}}");
    }

    static std::string path_for(std::string_view uri) {
        namespace fs = std::filesystem;
        if (uri.starts_with("file://localhost/")) uri.remove_prefix(16);
        else if (uri.starts_with("file:///")) uri.remove_prefix(7);
        else return {};
        std::string decoded;
        for (std::size_t i = 0; i < uri.size(); ++i) {
            if (uri[i] != '%') {
                decoded += uri[i];
                continue;
            }
            if (i + 2 >= uri.size()) return {};
            unsigned byte{};
            const auto end = uri.data() + i + 3;
            const auto parsed = std::from_chars(uri.data() + i + 1, end, byte, 16);
            if (parsed.ec != std::errc{} || parsed.ptr != end || byte == 0) return {};
            decoded += static_cast<char>(byte);
            i += 2;
        }
#if defined(_WIN32)
        if (decoded.size() > 2 && decoded[2] == ':') decoded.erase(0, 1);
#endif
        std::error_code ec;
        const auto path = fs::weakly_canonical(fs::path(std::u8string(decoded.begin(), decoded.end())), ec);
        return ec ? std::string{} : path.string();
    }

    static std::size_t utf8_width(unsigned char first) {
        if (first < 0xc0) return 1;
        if (first < 0xe0) return 2;
        if (first < 0xf0) return 3;
        return 4;
    }

    static Position position(const SourceFile& file, uint32_t offset) {
        const auto point = file.line_col(offset);
        const auto line = file.line_text(point.line);
        std::size_t units = 0;
        for (std::size_t i = 0; i < std::min(line.size(), std::size_t{point.col - 1});) {
            const auto width = utf8_width(static_cast<unsigned char>(line[i]));
            units += width == 4 ? 2 : 1;
            i += width;
        }
        return {point.line - 1, units};
    }

    static std::optional<uint32_t> offset(const SourceFile& file, const Json& point) {
        const auto line = point.at("line").number<uint32_t>();
        const auto column = point.at("character").number<uint32_t>();
        if (!line || !column || *line >= file.line_col(static_cast<uint32_t>(file.text().size())).line)
            return std::nullopt;
        const auto text = file.line_text(*line + 1);
        std::size_t i = 0;
        uint32_t units = 0;
        while (i < text.size() && units < *column) {
            const auto width = utf8_width(static_cast<unsigned char>(text[i]));
            units += width == 4 ? 2 : 1;
            i += width;
        }
        if (units != *column || i > text.size()) return std::nullopt;
        return static_cast<uint32_t>(text.data() - file.text().data() + i);
    }

    static std::string range(const SourceFile& file, Span span) {
        return "{\"start\":" + position(file, span.offset).json() +
               ",\"end\":" + position(file, span.end()).json() + "}";
    }

    void publish(const Document& document, const std::string& diagnostics) {
        send("{\"jsonrpc\":\"2.0\",\"method\":\"textDocument/publishDiagnostics\",\"params\":{\"uri\":" +
             json_string(document.uri) + ",\"version\":" + std::to_string(document.version) +
             ",\"diagnostics\":[" + diagnostics + "]}}");
    }

    void diagnose() {
        for (const auto& [path, document] : documents_) {
            const auto analysis = session_.analyze(path, options_, {}, &overlay_).value;
            const auto& program = analysis->program;
            std::string diagnostics;
            for (const auto& diagnostic : analysis->diagnostics.diagnostics()) {
                const auto where = program.locate(diagnostic.span);
                if (!where.source || where.source->path() != path) continue;
                if (!diagnostics.empty()) diagnostics += ',';
                diagnostics += "{\"range\":" + range(*where.source, where.span) + ",\"severity\":" +
                    std::to_string(diagnostic.severity == Severity::Error ? 1 :
                                   diagnostic.severity == Severity::Warning ? 2 : 3) +
                    ",\"code\":" + json_string(diagnostic.code) + ",\"source\":\"keelc\",\"message\":" +
                    json_string(diagnostic.message) + "}";
            }
            publish(document, diagnostics);
        }
    }

    std::string hover(const std::string& path, const Json& point) {
        const auto analysis = session_.analyze(path, options_, {}, &overlay_).value;
        const auto& program = analysis->program;
        if (program.sources.empty()) return "null";
        const auto& file = *program.sources.front();
        const auto at = offset(file, point);
        if (!at || *at >= file.text().size()) return "null";
        const auto identifier = [](unsigned char c) { return std::isalnum(c) || c == '_'; };
        if (!identifier(file.text()[*at])) return "null";
        uint32_t begin = *at;
        uint32_t end = *at + 1;
        while (begin > 0 && identifier(file.text()[begin - 1])) --begin;
        while (end < file.text().size() && identifier(file.text()[end])) ++end;
        const Span span{begin, end - begin};
        const auto name = file.slice(span);
        const auto* semantics = analysis->semantics ? &*analysis->semantics : nullptr;
        auto symbol = SemanticTooling(program, semantics, file).hover_symbol(name);
        std::string signature;
        if (semantics) {
            for (uint32_t i = 0; i < program.ast.exprs.size(); ++i) {
                if (program.ast.exprs.get(i).span.offset != begin) continue;
                const auto* ident = std::get_if<IdentExpr>(&program.ast.exprs.get(i).kind);
                if (!ident || ident->path.size() != 1) continue;
                const auto type = semantics->type_of(ExprId{i});
                if (type == semantics->types.unknown_type() || type == semantics->types.error_type()) continue;
                if (!symbol || symbol->kind != "function" || !semantics->types.function(type)) {
                    signature = std::string(name) + ": " + sema::spell_type(semantics->types, type);
                    symbol.reset();
                }
                break;
            }
        }
        if (symbol) signature = symbol->signature;
        if (signature.empty()) return "null";
        std::string markdown = "```keel\n" + signature + "\n```";
        if (symbol && !symbol->doc.empty()) markdown += "\n\n" + symbol->doc;
        return "{\"contents\":{\"kind\":\"markdown\",\"value\":" + json_string(markdown) +
               "},\"range\":" + range(file, span) + "}";
    }

    std::string formatting(const std::string& path) const {
        const SourceFile file(path, overlay_.at(path));
        DiagEngine diagnostics;
        const auto formatted = Formatter::format(file, diagnostics);
        if (!formatted || *formatted == file.text()) return "[]";
        return "[{\"range\":" + range(file, {0, static_cast<uint32_t>(file.text().size())}) +
               ",\"newText\":" + json_string(*formatted) + "}]";
    }

    bool dispatch(const Json& message) {
        const auto& id = message.at("id");
        const bool request = !id.source.empty();
        const auto method = message.at("method").text();
        if (message.at("jsonrpc").text() != "2.0" || method.empty() ||
            (request && !std::holds_alternative<std::monostate>(id.value) &&
             !std::holds_alternative<Json::Number>(id.value) && !std::holds_alternative<std::string>(id.value))) {
            error("null", -32600, "Invalid Request");
            return false;
        }
        if (method == "exit" && !request) return true;
        if (method == "initialize" && request && !initialized_) {
            initialized_ = true;
            reply(id.source, "{\"capabilities\":{\"positionEncoding\":\"utf-16\",\"textDocumentSync\":1,"
                "\"hoverProvider\":true,\"documentFormattingProvider\":true},\"serverInfo\":{\"name\":\"keelc\"}}");
        } else if (!initialized_ || shutdown_) {
            if (request) error(id.source, initialized_ ? -32600 : -32002,
                               initialized_ ? "Server shut down" : "Server not initialized");
        } else if (method == "shutdown" && request) {
            shutdown_ = true;
            reply(id.source, "null");
        } else {
            const auto& params = message.at("params");
            const auto& document = params.at("textDocument");
            const auto uri = document.at("uri").text();
            const auto path = path_for(uri);
            if (method == "textDocument/didOpen" && !request && !path.empty()) {
                overlay_[path] = document.at("text").text();
                documents_[path] = {uri, document.at("version").number<int64_t>().value_or(0)};
                diagnose();
            } else if (method == "textDocument/didChange" && !request && documents_.contains(path)) {
                auto& current = documents_.at(path);
                const auto version = document.at("version").number<int64_t>();
                if (version && *version <= current.version) return false;
                for (const auto& change : params.at("contentChanges").items()) {
                    if (!change.at("range").source.empty()) continue;
                    if (const auto* text = std::get_if<std::string>(&change.at("text").value)) overlay_[path] = *text;
                }
                current.version = version.value_or(current.version + 1);
                diagnose();
            } else if (method == "textDocument/didClose" && !request && documents_.contains(path)) {
                publish(documents_.at(path), "");
                documents_.erase(path);
                overlay_.erase(path);
                diagnose();
            } else if (method == "textDocument/hover" && request) {
                reply(id.source, path.empty() ? "null" : hover(path, params.at("position")));
            } else if (method == "textDocument/formatting" && request) {
                reply(id.source, overlay_.contains(path) ? formatting(path) : "[]");
            } else if (request) {
                error(id.source, -32601, "Method not found");
            }
        }
        return false;
    }
};

}  // namespace keel::driver
