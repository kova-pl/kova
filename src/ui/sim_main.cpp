#include "keel/ui/sim_window.hpp"

#include <fstream>
#include <iostream>
#include <iterator>
#include <locale>

int main(int argc, char** argv) {
    using namespace keel::ui;
    if (argc != 3 || std::string_view(argv[1]) != "--trace") {
        std::cerr << "usage: keel_ui_sim --trace <view.hir.json>\n";
        return 2;
    }
    try {
        std::ifstream input(argv[2], std::ios::binary);
        if (!input) throw std::runtime_error("cannot open ViewHIR input");
        const std::string json{std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
        SimWindow sim({1280, 800});
        sim.mount_view_hir(keel::view_backend::parse_view_hir_json(json));
        std::cout.imbue(std::locale::classic());
        write_trace(std::cout, sim);
    } catch (const std::exception& error) {
        std::cerr << "keel_ui_sim: " << error.what() << '\n';
        return 1;
    }
}
