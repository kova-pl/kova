/* Materialize the portable Stage-1 bitcode seed with LLVM and LLD. */
#include "llvm_bridge.h"

#include <stdio.h>
#include <string.h>

static int link_object(const char *output, int argc, char **argv) {
    const keel_llvm_bridge_target target = {KEEL_LLVM_BRIDGE_NATIVE, NULL};
    const keel_llvm_bridge_link_options link = {
        target, KEEL_LLVM_BRIDGE_NATIVE_EXECUTABLE, output,
        (const char *const *)argv, (size_t)argc,
    };
    keel_llvm_bridge_error error = {{0}};
    if (keel_llvm_bridge_link_native(&link, &error) != KEEL_LLVM_BRIDGE_OK) {
        fprintf(stderr, "kova-seed-boot: %s\n", error.message);
        return 1;
    }
    return 0;
}

int main(int argc, char **argv) {
    uint32_t level;
    if (argc == 3 && strcmp(argv[1], "__internal_llvm_worker") == 0)
        return (int)keel_llvm_bridge_worker_entry(argv[2]);
    if (argc >= 4 && strcmp(argv[1], "--link-object") == 0)
        return link_object(argv[2], argc - 3, argv + 3);
    if (argc < 7 || strcmp(argv[5], "--") != 0 ||
        (strcmp(argv[4], "--opt=0") != 0 && strcmp(argv[4], "--opt=2") != 0 &&
         strcmp(argv[4], "--release") != 0)) {
        fprintf(stderr, "Usage: %s <seed.bc> <executable> <object> --opt=0|--opt=2|--release -- <linker inputs>\n", argv[0]);
        return 2;
    }
    level = strcmp(argv[4], "--release") == 0 ? 3u : (uint32_t)(argv[4][6] - '0');
    const keel_llvm_bridge_target target = {KEEL_LLVM_BRIDGE_NATIVE, NULL};
    const keel_llvm_bridge_cgu_options compile = {target, level, 1, NULL};
    keel_llvm_bridge_error error = {{0}};
    keel_llvm_bridge_cgu *cgu = NULL;
    keel_llvm_bridge_status status = keel_llvm_bridge_cgu_create(&compile, &cgu, &error);
    if (status == KEEL_LLVM_BRIDGE_OK)
        status = keel_llvm_bridge_cgu_load_portable_bitcode(cgu, argv[1], &error);
    if (status == KEEL_LLVM_BRIDGE_OK && level > 0)
        status = keel_llvm_bridge_cgu_optimize(cgu, level, &error);
    if (status == KEEL_LLVM_BRIDGE_OK)
        status = keel_llvm_bridge_cgu_emit_object(cgu, argv[3], NULL, &error);
    keel_llvm_bridge_cgu_destroy(cgu);
    if (status != KEEL_LLVM_BRIDGE_OK) {
        fprintf(stderr, "kova-seed-boot: %s\n", error.message);
        return 1;
    }
    return link_object(argv[2], argc - 6, argv + 6);
}
