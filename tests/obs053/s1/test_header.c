#include <kova/runtime/kova_obs_v3.h>

int main(void) {
    kova_obs_header_v3_t frame = {0};
    return sizeof(frame) != 256 || sizeof(kova_obs_record_t) != 32;
}
