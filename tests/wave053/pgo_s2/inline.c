#include "kova/runtime/kpgo.h"

void branch(kpgo_tls_state worker, int taken) {
    kpgo_increment(worker, taken ? 1 : 2);
}
