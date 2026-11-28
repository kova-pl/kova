#include "ui_sim.hpp"

#if KEEL_HAS_UI_SIM
#include "keel/ui/sim_window.hpp"
#include <locale>
#endif

#include <iostream>

namespace keel::ui_tool {

int run_sim(const Arguments& args) {
    constexpr auto usage = "usage: keel-ui sim --trace <view.hir.json>\n";
    if (args.size() == 1 && (args[0] == "--help" || args[0] == "-h")) {
        std::cout << usage;
        return 0;
    }
#if KEEL_HAS_UI_SIM
    if (args.size() != 2 || args[0] != "--trace") {
        std::cerr << usage;
        return 2;
    }
    ui::SimWindow sim({1280, 800});
    sim.mount_view_hir(view_backend::parse_view_hir_json(read_file(args[1])));
    std::cout.imbue(std::locale::classic());
    ui::write_trace(std::cout, sim);
    return 0;
#else
    std::cerr << "keel-ui sim requires KEEL_ENABLE_UI_SIM=ON\n";
    return 2;
#endif
}

} // namespace keel::ui_tool
