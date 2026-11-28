#pragma once

#include <string>

namespace keel::driver {

struct ProjectImportContext {
    std::string root;
    bool x_dependency = false;
};

}  // namespace keel::driver
