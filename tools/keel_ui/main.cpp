#include "ui_build.hpp"
#include "ui_dev.hpp"
#include "ui_fmt.hpp"
#include "ui_lint.hpp"
#include "ui_sim.hpp"

#include <iostream>

int main(int argc, char** argv) {
    using namespace keel::ui_tool;
    constexpr auto usage =
        "usage: keel-ui <command> [args...]\n"
        "\n"
        "  check   Check UI sources and emit ViewHIR or state schemas\n"
        "  dev     Start the UI preview and watch for changes\n"
        "  fmt     Format Keel sources and order Props fields\n"
        "  lint    Report compiler and UI lint warnings\n"
        "  sim     Trace a ViewHIR unit in the headless simulator\n"
        "  build   Build a native UI executable or web assets\n";
    const std::string_view command = argc > 1 ? argv[1] : "";
    if (command == "--help" || command == "-h") {
        std::cout << usage;
        return 0;
    }
    try {
        const auto directory = executable_directory(argv[0]);
        const KeelcClient client(directory);
        Arguments args;
        for (int i = 2; i < argc; ++i) args.emplace_back(argv[i]);
        if (command == "check") return run_check(client, args);
        if (command == "dev") return run_dev(client, args);
        if (command == "fmt") return run_fmt(client, args);
        if (command == "lint") return run_lint(client, args);
        if (command == "sim") return run_sim(args);
        if (command == "build") return run_build(client, args, directory);
        if (!command.empty()) std::cerr << "keel-ui: unknown command '" << command << "'\n";
        std::cerr << usage;
        return 2;
    } catch (const std::invalid_argument& error) {
        std::cerr << "keel-ui: " << error.what() << '\n';
        return 2;
    } catch (const std::exception& error) {
        std::cerr << "keel-ui: " << error.what() << '\n';
        return 1;
    }
}
