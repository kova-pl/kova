/* The seed uses the shared chunk pool until the Kova cache can be linked. */
#include <stdlib.h>

struct arena_cache;

struct arena_cache* kova_mem_create_thread_cache(void) { return NULL; }

void kova_mem_destroy_thread_cache(struct arena_cache* cache) {
    if (cache) abort();
}
