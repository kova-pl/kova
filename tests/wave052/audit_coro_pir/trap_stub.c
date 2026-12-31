#include <stdbool.h>

/* Bodyless extern returning normally despite matching "keel_trap*" prefix. */
void keel_trap_extern_noop(bool flag) {
    (void)flag;
}
