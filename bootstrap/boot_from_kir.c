// bootstrap/boot_from_kir.c
// Minimal Stage-0-frontend-free bootstrap driver (C11).
// Materializes the self-hosted Stage-1 compiler directly from bootstrap/stage1_seed.kir
// via the C-ABI KIR backend without compiling or invoking the C++ Stage-0 frontend.

#include "keel/codegen/kir_backend.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void print_usage(const char* argv0) {
    fprintf(stderr,
            "Usage: %s <seed.kir> <out_exe> [--opt=0|2|3|--release] [--keep-obj=<path>]\n",
            argv0);
}

int main(int argc, char** argv) {
    if (argc < 3) {
        print_usage(argv[0]);
        return 2;
    }

    const char* kir_path = argv[1];
    const char* out_exe = argv[2];
    const char* keep_obj = "";
    int64_t opt_level = 3;

    for (int i = 3; i < argc; ++i) {
        const char* arg = argv[i];
        if (strcmp(arg, "--release") == 0 || strcmp(arg, "-O3") == 0 || strcmp(arg, "--opt=3") == 0) {
            opt_level = 3;
        } else if (strcmp(arg, "-O2") == 0 || strcmp(arg, "--opt=2") == 0) {
            opt_level = 2;
        } else if (strcmp(arg, "-O0") == 0 || strcmp(arg, "--opt=0") == 0) {
            opt_level = 0;
        } else if (strncmp(arg, "--keep-obj=", 11) == 0) {
            keep_obj = arg + 11;
        } else {
            fprintf(stderr, "keelc-seed-boot: unknown option: %s\n", arg);
            print_usage(argv[0]);
            return 2;
        }
    }

    FILE* fp = fopen(kir_path, "rb");
    if (!fp) {
        fprintf(stderr, "keelc-seed-boot: failed to open seed KIR: %s\n", kir_path);
        return 3;
    }
    if (fseek(fp, 0, SEEK_END) != 0) {
        fclose(fp);
        fprintf(stderr, "keelc-seed-boot: fseek failed on %s\n", kir_path);
        return 4;
    }
    long size = ftell(fp);
    if (size < 0 || fseek(fp, 0, SEEK_SET) != 0) {
        fclose(fp);
        fprintf(stderr, "keelc-seed-boot: invalid file size on %s\n", kir_path);
        return 4;
    }

    char* kir_buf = (char*)malloc((size_t)size + 1);
    if (!kir_buf) {
        fclose(fp);
        fprintf(stderr, "keelc-seed-boot: out of memory allocating %ld bytes\n", size);
        return 5;
    }

    size_t nread = fread(kir_buf, 1, (size_t)size, fp);
    fclose(fp);
    if (nread != (size_t)size) {
        free(kir_buf);
        fprintf(stderr, "keelc-seed-boot: short read on %s\n", kir_path);
        return 6;
    }
    kir_buf[size] = '\0';

    int64_t rc = keel_backend_link_kir(kir_buf, out_exe, keep_obj, opt_level,
                                       /*link_self_backend=*/1, "");
    free(kir_buf);
    return (int)rc;
}
