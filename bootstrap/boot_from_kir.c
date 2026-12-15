/* Materialize portable Stage-1 and runtime bitcode seeds with LLVM and LLD. */
#include "llvm_bridge.h"

#include <stdio.h>
#include <string.h>

static int parse_opt_level(const char *flag, uint32_t *out_level) {
    if (strcmp(flag, "--opt=0") == 0) {
        *out_level = 0u;
        return 0;
    }
    if (strcmp(flag, "--opt=2") == 0) {
        *out_level = 2u;
        return 0;
    }
    if (strcmp(flag, "--release") == 0) {
        *out_level = 3u;
        return 0;
    }
    return -1;
}

static int compile_portable_bitcode(const char *seed_path, const char *object_path, uint32_t level) {
    const keel_llvm_bridge_target target = {KEEL_LLVM_BRIDGE_NATIVE, NULL};
    const keel_llvm_bridge_cgu_options compile = {target, level, 1, NULL};
    keel_llvm_bridge_error error = {{0}};
    keel_llvm_bridge_cgu *cgu = NULL;
    keel_llvm_bridge_status status = keel_llvm_bridge_cgu_create(&compile, &cgu, &error);
    if (status == KEEL_LLVM_BRIDGE_OK)
        status = keel_llvm_bridge_cgu_load_portable_bitcode(cgu, seed_path, &error);
    if (status == KEEL_LLVM_BRIDGE_OK)
        status = keel_llvm_bridge_cgu_emit_object(cgu, object_path, NULL, &error);
    keel_llvm_bridge_cgu_destroy(cgu);
    if (status != KEEL_LLVM_BRIDGE_OK) {
        fprintf(stderr, "kova-seed-boot: %s\n", error.message);
        return 1;
    }
    return 0;
}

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
    uint32_t level = 0;
    int sep = 5;
    const char *rt_seed = NULL;
    const char *rt_object = NULL;
    if (argc == 3 && strcmp(argv[1], "__internal_llvm_worker") == 0)
        return (int)keel_llvm_bridge_worker_entry(argv[2]);
    if (argc >= 4 && strcmp(argv[1], "--link-object") == 0)
        return link_object(argv[2], argc - 3, argv + 3);
    if (argc == 5 && strcmp(argv[1], "--emit-object") == 0) {
        if (parse_opt_level(argv[4], &level) != 0) {
            fprintf(stderr, "Usage: %s --emit-object <seed.bc> <object> --opt=0|--opt=2|--release\n", argv[0]);
            return 2;
        }
        return compile_portable_bitcode(argv[2], argv[3], level);
    }
    if (argc >= 10 && strcmp(argv[5], "--rt-seed") == 0) {
        rt_seed = argv[6];
        rt_object = argv[7];
        sep = 8;
    }
    if (argc < sep + 2 || strcmp(argv[sep], "--") != 0 || parse_opt_level(argv[4], &level) != 0) {
        fprintf(stderr, "Usage: %s <seed.bc> <executable> <object> --opt=0|--opt=2|--release [--rt-seed <rt.bc> <rt.o>] -- <linker inputs>\n", argv[0]);
        return 2;
    }
    if (compile_portable_bitcode(argv[1], argv[3], level) != 0)
        return 1;
    if (rt_seed != NULL && compile_portable_bitcode(rt_seed, rt_object, level) != 0)
        return 1;
    return link_object(argv[2], argc - (sep + 1), argv + (sep + 1));
}
