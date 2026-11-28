#pragma once

#include "keel/runtime/rt_args.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Both Bridge spellings use the same argument and domain state. */
void kovar_rt_set_args(int argc, char** argv);
int64_t kovar_argc(void);
const char* kovar_argv(int64_t index);
void kovar_rt_domain_boot(void);
void kovar_rt_domain_shutdown(void);

#ifdef __cplusplus
}
#endif
