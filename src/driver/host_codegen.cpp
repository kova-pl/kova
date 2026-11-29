#include "host_codegen.hpp"
#include "../codegen/kir_instrumentation.hpp"
#include "json_string.hpp"

#include "keel/build/ephemeral_probe.hpp"
#include "keel/build/obs_manifest.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/codegen/debug_decode.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/common/sha256.hpp"
#include "keel/common/target.hpp"
#include "keel/runtime/rt_test.h"
#include "keel/common/json.hpp"
#include "keel/kir/ir.hpp"

#include <algorithm>
#include <charconv>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <set>
#include <sstream>
#include <stdexcept>

namespace keel::driver {

#include "host_codegen.inc"

}  // namespace keel::driver
