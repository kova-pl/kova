// Cold-start bootstrap from LLVM assembly through the LLVM/LLD C ABI.
#include "keel/shim/llvm_lld_shim.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static char* read_seed(const char* path, size_t* len) {
    FILE* file = fopen(path, "rb");
    if (!file) return NULL;
    char* bytes = NULL;
    if (fseek(file, 0, SEEK_END) == 0) {
        long size = ftell(file);
        if (size >= 0 && fseek(file, 0, SEEK_SET) == 0) {
            *len = (size_t)size;
            bytes = malloc(*len ? *len : 1);
            if (bytes && fread(bytes, 1, *len, file) != *len) {
                free(bytes);
                bytes = NULL;
            }
        }
    }
    fclose(file);
    return bytes;
}

static char* reserve_object_path(const char* executable) {
    struct timespec now;
    if (!timespec_get(&now, TIME_UTC)) return NULL;
    size_t cap = strlen(executable) + 64;
    char* path = malloc(cap);
    if (!path) return NULL;
    for (unsigned attempt = 0; attempt < 100; ++attempt) {
        snprintf(path, cap, "%s.boot-%jd-%ld-%u.o", executable,
                 (intmax_t)now.tv_sec, now.tv_nsec, attempt);
        FILE* file = fopen(path, "wbx");
        if (file) {
            fclose(file);
            return path;
        }
        if (errno != EEXIST) break;
    }
    free(path);
    return NULL;
}

int main(int argc, char** argv) {
    int first_arg;
    if (argc >= 5 && strcmp(argv[3], "--link-args") == 0) {
        first_arg = 4;
    } else if (argc == 4 && argv[3][0] == '@' && argv[3][1] != '\0') {
        first_arg = 3;
    } else {
        fprintf(stderr, "Usage: %s <seed.ll> <out_exe> (--link-args <lld args...> | @<response-file>)\n"
                        "Supply the platform's linker flags, libkeel_rt.a and any host objects as LLD arguments.\n",
                argv[0]);
        return 2;
    }

    size_t seed_len;
    char* seed = read_seed(argv[1], &seed_len);
    if (!seed) {
        fprintf(stderr, "keelc-ll-seed-boot: could not read seed %s\n", argv[1]);
        return 1;
    }
    char* object = reserve_object_path(argv[2]);
    if (!object) {
        fprintf(stderr, "keelc-ll-seed-boot: could not create a temporary object next to %s\n", argv[2]);
        free(seed);
        return 1;
    }

    const KeelLlvmCompileConfig cfg = {
        .version = KEEL_LLVM_COMPILE_CONFIG_VERSION,
        .opt_level = 3,
        .pic = 1,
        .portable_seed_override = 1,
    };
    char error[8192];
    int64_t status = keel_llvm_compile_ll_to_obj_in_process(seed, seed_len, &cfg, object, error, sizeof error);
    free(seed);
    if (status != 0) {
        fprintf(stderr, "keelc-ll-seed-boot: LLVM compilation failed\n%s\n", error);
    } else {
        const char** args = calloc((size_t)(argc - first_arg) + 4, sizeof(*args));
#ifdef _WIN32
        size_t output_cap = strlen(argv[2]) + sizeof("/out:");
        char* output = malloc(output_cap);
        if (output) snprintf(output, output_cap, "/out:%s", argv[2]);
#else
        const char* output = argv[2];
#endif
        if (!args || !output) {
            fprintf(stderr, "keelc-ll-seed-boot: could not allocate linker arguments\n");
            status = 1;
        } else {
            int count = 0;
            args[count++] = argv[0];
            args[count++] = object;
            for (int i = first_arg; i < argc; ++i) args[count++] = argv[i];
#ifndef _WIN32
            args[count++] = "-o";
#endif
            args[count++] = output;
            status = keel_lld_link(0, count, args, error, sizeof error);
            if (status != 0) fprintf(stderr, "keelc-ll-seed-boot: link failed\n%s\n", error);
        }
#ifdef _WIN32
        free(output);
#endif
        free(args);
    }
    remove(object);
    free(object);
    return status == 0 ? 0 : 1;
}
