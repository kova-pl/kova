#include "keel/obs/agent_stream.hpp"

#include <cstdio>
#include <cstdlib>
#include <string>
#include <string_view>
#include <vector>

#if !defined(_WIN32)
#include <cerrno>
#include <pthread.h>
#include <signal.h>
#include <unistd.h>
#endif

namespace {

using keel::obs::AgentStreamSink;
using keel::obs::JsonValue;
using keel::obs::json_escape;

void check(bool condition, const char* message) {
    if (condition) return;
    std::fprintf(stderr, "%s\n", message);
    std::exit(EXIT_FAILURE);
}

void test_callback_stream() {
    const std::string text = "quote=\" slash=\\ newline=\n control=\x01 " "\xc3\xa9\xff";
    const std::string escaped =
        R"(quote=\" slash=\\ newline=\n control=\u0001 )" "\xc3\xa9\xef\xbf\xbd";
    check(json_escape(text) == escaped, "JSON escaping must preserve valid UTF-8 and replace invalid bytes");

    std::vector<std::string> lines;
    AgentStreamSink sink([&](std::string_view line) { lines.emplace_back(line); });
    check(sink.enabled(), "callback sink must be enabled");
    check(sink.emit("build\n", JsonValue::object({
        {"fields", JsonValue::array({
            JsonValue::integer(42),
            JsonValue::boolean(true),
            JsonValue::null(),
            JsonValue::object({{"text", JsonValue::string(text)}}),
        })},
    })), "callback emit must succeed");

    const std::string expected = R"({"event":"build\n","fields":[42,true,null,{"text":")"
                                 + escaped + "\"}]}\n";
    check(lines.size() == 1 && lines.front() == expected,
          "callback must receive one complete JSONL record");

    AgentStreamSink disabled(-1);
    check(!disabled.enabled() && !disabled.emit("build"), "negative descriptor must disable the sink");
}

#if !defined(_WIN32)
void test_descriptor_stream() {
    int fds[2];
    check(pipe(fds) == 0, "could not open agent stream pipe");
    {
        AgentStreamSink sink(fds[1]);
        check(sink.emit("start") && sink.emit("done"), "descriptor emits must succeed");
    }
    check(close(fds[1]) == 0, "sink must leave the descriptor open for its owner");

    char buffer[64];
    std::string output;
    ssize_t count;
    while ((count = read(fds[0], buffer, sizeof(buffer))) > 0) {
        output.append(buffer, static_cast<std::size_t>(count));
    }
    check(count == 0 && close(fds[0]) == 0, "could not read agent stream pipe");
    check(output == "{\"event\":\"start\"}\n{\"event\":\"done\"}\n",
          "descriptor must receive one JSONL record per emit");
}

void test_broken_pipe() {
    struct sigaction action{};
    action.sa_handler = SIG_DFL;
    sigemptyset(&action.sa_mask);
    sigset_t sigpipe;
    sigemptyset(&sigpipe);
    sigaddset(&sigpipe, SIGPIPE);
    check(sigaction(SIGPIPE, &action, nullptr) == 0 &&
              pthread_sigmask(SIG_UNBLOCK, &sigpipe, nullptr) == 0,
          "could not enable default SIGPIPE behavior");

    int fds[2];
    check(pipe(fds) == 0 && close(fds[0]) == 0, "could not create a broken pipe");
    AgentStreamSink sink(fds[1]);
    check(!sink.emit("build") && errno == EPIPE, "broken pipe must return EPIPE");
    check(close(fds[1]) == 0, "could not close the broken pipe");
}
#endif

} // namespace

int main() {
    test_callback_stream();
#if !defined(_WIN32)
    test_descriptor_stream();
    test_broken_pipe();
#endif
}
