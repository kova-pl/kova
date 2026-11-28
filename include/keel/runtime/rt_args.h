#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

void keel_rt_set_args(int argc, char** argv);
int64_t keel_argc(void);
const char* keel_argv(int64_t index);

#ifdef __cplusplus
}
#endif
