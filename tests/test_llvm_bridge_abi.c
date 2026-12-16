#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#elif !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "llvm_bridge.h"

#if defined(__APPLE__)
#include <mach-o/loader.h>
#include <stdbool.h>
extern bool keel_macho_stack(const char *path, const char *const *args, size_t count);
#endif
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef _WIN32
#include <pthread.h>
#endif
#if defined(__linux__)
#include <sys/statvfs.h>
#include <unistd.h>
#endif

#if KEEL_LLVM_BRIDGE_ABI_VERSION != 1
#error This regression exercises LLVM bridge ABI v1.
#endif

static const char plain_ir[] = "define i32 @main() { ret i32 0 }\n";
static keel_llvm_bridge_error error;

#define CHECK(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "line %d: %s\n", __LINE__, #condition); \
        exit(1); \
    } \
} while (0)

static void check_status(keel_llvm_bridge_status got, keel_llvm_bridge_status expected, int line)
{
    if (got != expected || !memchr(error.message, '\0', sizeof(error.message)) ||
        (got == KEEL_LLVM_BRIDGE_OK) != (error.message[0] == '\0')) {
        fprintf(stderr, "line %d: status %d, expected %d, diagnostic: %.*s\n",
                line, (int)got, (int)expected, (int)sizeof(error.message), error.message);
        exit(1);
    }
}

/* Poison before the call, retaining its diagnostic for content assertions. */
#define STATUS(call, expected) do { \
    memset(error.message, 'x', sizeof(error.message)); \
    check_status((call), (expected), __LINE__); \
} while (0)

static void make_path(char *path, size_t size, const char *directory, const char *file)
{
    int written = snprintf(path, size, "%s/%s", directory, file);
    CHECK(written > 0 && (size_t)written < size);
}

static int file_contains(const char *path, const void *needle, size_t length)
{
    FILE *file = fopen(path, "rb");
    unsigned char *bytes;
    size_t i, size;
    long end;
    int found = 0;
    CHECK(file != NULL);
    CHECK(fseek(file, 0, SEEK_END) == 0);
    end = ftell(file);
    CHECK(end > 0);
    size = (size_t)end;
    CHECK(fseek(file, 0, SEEK_SET) == 0);
    bytes = malloc(size);
    CHECK(bytes != NULL);
    CHECK(fread(bytes, 1, size, file) == size);
    CHECK(fclose(file) == 0);
    for (i = 0; length <= size - i; ++i) {
        if (memcmp(bytes + i, needle, length) == 0) {
            found = 1;
            break;
        }
    }
    free(bytes);
    return found;
}

static keel_llvm_bridge_cgu *create(const keel_llvm_bridge_cgu_options *options)
{
    keel_llvm_bridge_cgu *cgu = NULL;
    STATUS(keel_llvm_bridge_cgu_create(options, &cgu, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(cgu != NULL);
    return cgu;
}

static keel_llvm_bridge_cgu_options native_options(void)
{
    keel_llvm_bridge_cgu_options options = {{KEEL_LLVM_BRIDGE_NATIVE, NULL}, 0, 1, NULL};
    return options;
}

static void load_plain(keel_llvm_bridge_cgu *cgu)
{
    size_t length = sizeof(plain_ir) - 1;
    char *bytes = malloc(length);
    CHECK(bytes != NULL);
    memcpy(bytes, plain_ir, length);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, bytes, length, &error), KEEL_LLVM_BRIDGE_OK);
    free(bytes);
}

static void check_frame_size(keel_llvm_bridge_cgu_options options, const char *word,
                             const char *size, const char *marker, int valid)
{
    char ir[1024];
    const int length = snprintf(ir, sizeof(ir),
        "declare ptr @keel_async_frame_alloc(%s)\n"
        "declare void @keel_async_frame_push(ptr, ptr, i32)\n"
        "define ptr @test(%s %%n) {\n"
        "  %%mem = call ptr @keel_async_frame_alloc(%s %s) %s\n"
        "  call void @keel_async_frame_push(ptr %%mem, ptr null, i32 32) %s\n"
        "  ret ptr %%mem\n}\n", word, word, word, size, marker, marker);
    CHECK(length > 0 && (size_t)length < sizeof(ir));
    for (int pass = 0; pass < 2; ++pass) {
        keel_llvm_bridge_cgu *cgu = create(&options);
        STATUS(keel_llvm_bridge_cgu_load_ir(cgu, ir, (size_t)length, &error), KEEL_LLVM_BRIDGE_OK);
        STATUS(pass ? keel_llvm_bridge_cgu_optimize(cgu, 2, &error)
                    : keel_llvm_bridge_cgu_run_coroutine_passes(cgu, &error),
               valid ? KEEL_LLVM_BRIDGE_OK : KEEL_LLVM_BRIDGE_INVALID_IR);
        if (!valid)
            CHECK(strstr(error.message, "frame.sl") != NULL);
        keel_llvm_bridge_cgu_destroy(cgu);
    }
}

static void test_frame_sizes(int has_wasm)
{
    const char *owner = "\"keel.frame.owner\"=\"frame.sl\"";
    const char *word = sizeof(void *) == 8 ? "i64" : "i32";
    check_frame_size(native_options(), word, "32", owner, 1);
    check_frame_size(native_options(), word, "48", owner, 0);
    check_frame_size(native_options(), word, "%n", owner, 0);
    check_frame_size(native_options(), word, "%n", "", 1);
    if (sizeof(void *) == 8)
        check_frame_size(native_options(), word, "4294967328", owner, 0);
    if (has_wasm) {
        const keel_llvm_bridge_cgu_options wasm = {{KEEL_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"}, 0, 1, NULL};
        check_frame_size(wasm, "i32", "32", owner, 1);
        check_frame_size(wasm, "i64", "32", owner, 0);
    }
}

static void test_module_builder(const char *directory)
{
    const keel_llvm_bridge_cgu_options options = native_options();
    keel_llvm_bridge_cgu *cgu = create(&options);
    void *module = NULL;
    void *duplicate;
    char output[4096];

    CHECK(keel_llvm_bridge_module_api(1) != NULL);
    CHECK(keel_llvm_bridge_module_api(0) == NULL);
    STATUS(keel_llvm_bridge_cgu_finish_module(cgu, &error), KEEL_LLVM_BRIDGE_INVALID_STATE);
    STATUS(keel_llvm_bridge_cgu_begin_module(cgu, "builder.kova", &module, &error),
           KEEL_LLVM_BRIDGE_OK);
    CHECK(module != NULL);
    duplicate = module;
    STATUS(keel_llvm_bridge_cgu_begin_module(cgu, "second.kova", &duplicate, &error),
           KEEL_LLVM_BRIDGE_INVALID_STATE);
    CHECK(duplicate == NULL);
    STATUS(keel_llvm_bridge_cgu_optimize_sanitized(cgu, 2, KEEL_LLVM_BRIDGE_SANITIZER_NONE, &error),
           KEEL_LLVM_BRIDGE_INVALID_STATE);
    STATUS(keel_llvm_bridge_cgu_finish_module(cgu, &error), KEEL_LLVM_BRIDGE_OK);
    STATUS(keel_llvm_bridge_cgu_finish_module(cgu, &error), KEEL_LLVM_BRIDGE_INVALID_STATE);
    STATUS(keel_llvm_bridge_cgu_optimize(cgu, 2, &error), KEEL_LLVM_BRIDGE_OK);
    make_path(output, sizeof(output), directory, "built module.ll");
    STATUS(keel_llvm_bridge_cgu_emit_ir(cgu, output, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(file_contains(output, "builder.kova", sizeof("builder.kova") - 1));
    CHECK(remove(output) == 0);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_begin_module(cgu, "abandoned.kova", &module, &error),
           KEEL_LLVM_BRIDGE_OK);
    keel_llvm_bridge_cgu_destroy(cgu);
}

static void test_coff_o0_dead_code(const char *directory, keel_llvm_bridge_target target)
{
    const char ir[] = "declare void @unused_coff_dependency()\n"
                      "define internal void @dead() { call void @unused_coff_dependency()\n ret void }\n"
                      "define void @public_coff_entry() { ret void }\n";
    const keel_llvm_bridge_cgu_options options = {target, 0, 1, NULL};
    keel_llvm_bridge_cgu *cgu = create(&options);
    char inspected[4096], object[4096];
    make_path(inspected, sizeof(inspected), directory, "coff inspect.ll");
    make_path(object, sizeof(object), directory, "coff strip.o");
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, ir, sizeof(ir) - 1, &error), KEEL_LLVM_BRIDGE_OK);
    STATUS(keel_llvm_bridge_cgu_emit_ir(cgu, inspected, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(file_contains(inspected, "@dead()", sizeof("@dead()") - 1));
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(!file_contains(object, "unused_coff_dependency", sizeof("unused_coff_dependency") - 1));
    CHECK(file_contains(object, "public_coff_entry", sizeof("public_coff_entry") - 1));
    CHECK(remove(inspected) == 0 && remove(object) == 0);
    keel_llvm_bridge_cgu_destroy(cgu);
}

#if defined(__x86_64__) || defined(_M_X64)
static void test_x86_target(void)
{
    const keel_llvm_bridge_cgu_options options = {
        {KEEL_LLVM_BRIDGE_NATIVE, "x86_64-unknown-linux-gnu"}, 0, 1, NULL
    };
    keel_llvm_bridge_cgu *cgu = create(&options);
    keel_llvm_bridge_target_info info;
    STATUS(keel_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(strcmp(info.triple, options.target.triple) == 0 && *info.data_layout);
    keel_llvm_bridge_cgu_destroy(cgu);
}
#endif

static void test_fatal_emission(const char *directory)
{
    const char ir[] = "declare void @llvm.x86.sse2.pause()\n"
                      "define void @f() { call void @llvm.x86.sse2.pause()\n ret void }\n";
    keel_llvm_bridge_cgu_options options = {
        {KEEL_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"}, 0, 0, NULL
    };
    keel_llvm_bridge_cgu *cgu = create(&options);
    char object[4096];
    make_path(object, sizeof(object), directory, "failed emission.o");
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, ir, sizeof(ir) - 1, &error), KEEL_LLVM_BRIDGE_OK);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KEEL_LLVM_BRIDGE_EMIT_FAILED);
    CHECK(strstr(error.message, "llvm.x86.sse2.pause") != NULL);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KEEL_LLVM_BRIDGE_INVALID_STATE);
    keel_llvm_bridge_cgu_destroy(cgu);
    (void)remove(object);
}

static void test_lifecycle(const char *directory, int has_wasm)
{
    keel_llvm_bridge_cgu_options options = native_options();
    keel_llvm_bridge_target_info info = {"old triple", "old layout"};
    keel_llvm_bridge_cgu *cgu = create(&options);
    keel_llvm_bridge_cgu *out = cgu;
    char missing[4096];
    const char bad_asm[] = "module asm \"invalid_bridge_instruction\"\n"
                           "define void @f() { ret void }";
    const char embedded_nul[] = "define void @f() { ret void }\0trailing bytes";
    const char *invalid_ir[] = {
        "this is not LLVM assembly",
        ("define i32 @f() { entry: br label %next\n"
         " next: %x = phi i32 [ 0, %next ]\n ret i32 %x }"),
        "target datalayout = \"E-p:16:16\"\ndefine void @f() { ret void }",
        "target triple = \"wasm32-unknown-unknown\"\ndefine void @f() { ret void }"
    };
    size_t i;

    STATUS(keel_llvm_bridge_cgu_create(NULL, &out, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(out == NULL);
    STATUS(keel_llvm_bridge_cgu_create(&options, NULL, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(keel_llvm_bridge_cgu_get_target_info(NULL, &info, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(info.triple == NULL && info.data_layout == NULL);
    STATUS(keel_llvm_bridge_cgu_get_target_info(cgu, NULL, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(keel_llvm_bridge_cgu_load_ir(NULL, plain_ir, sizeof(plain_ir) - 1, &error),
           KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(keel_llvm_bridge_cgu_emit_object(NULL, "unused.o", NULL, &error),
           KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, "unused.o", NULL, &error), KEEL_LLVM_BRIDGE_INVALID_STATE);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, plain_ir, sizeof(plain_ir) - 1, &error),
           KEEL_LLVM_BRIDGE_INVALID_STATE);
    keel_llvm_bridge_cgu_destroy(cgu);
    /* The handle was released. NULL can be passed repeatedly. */
    cgu = NULL;
    keel_llvm_bridge_cgu_destroy(cgu);
    keel_llvm_bridge_cgu_destroy(cgu);

    options.codegen_opt_level = 1;
    STATUS(keel_llvm_bridge_cgu_create(&options, &out, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(out == NULL);
    options.codegen_opt_level = 3;
    options.position_independent = 2;
    STATUS(keel_llvm_bridge_cgu_create(&options, &out, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    options.position_independent = 1;
    options.split_dwarf_name = "";
    STATUS(keel_llvm_bridge_cgu_create(&options, &out, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    options.split_dwarf_name = NULL;
    options.target.kind = 0;
    STATUS(keel_llvm_bridge_cgu_create(&options, &out, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    options.target.kind = KEEL_LLVM_BRIDGE_WASM64;
    STATUS(keel_llvm_bridge_cgu_create(&options, &out, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    options.target.triple = "wasm32-unknown-unknown";
    STATUS(keel_llvm_bridge_cgu_create(&options, &out, &error), KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET);
    if (!has_wasm) {
        options.target.kind = KEEL_LLVM_BRIDGE_WASM32;
        STATUS(keel_llvm_bridge_cgu_create(&options, &out, &error), KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET);
    }
    options.target.kind = KEEL_LLVM_BRIDGE_NATIVE;
    options.target.triple = "aarch64-apple-darwin";
    options.split_dwarf_name = "unsupported.dwo";
    STATUS(keel_llvm_bridge_cgu_create(&options, &out, &error), KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET);

    options = native_options();
    for (i = 0; i < sizeof(invalid_ir) / sizeof(invalid_ir[0]); ++i) {
        cgu = create(&options);
        STATUS(keel_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KEEL_LLVM_BRIDGE_OK);
        STATUS(keel_llvm_bridge_cgu_load_ir(cgu, invalid_ir[i], strlen(invalid_ir[i]), &error),
               KEEL_LLVM_BRIDGE_INVALID_IR);
        STATUS(keel_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KEEL_LLVM_BRIDGE_INVALID_STATE);
        CHECK(info.triple == NULL && info.data_layout == NULL);
        CHECK(keel_llvm_bridge_cgu_load_ir(cgu, plain_ir, sizeof(plain_ir) - 1, NULL) ==
              KEEL_LLVM_BRIDGE_INVALID_STATE);
        keel_llvm_bridge_cgu_destroy(cgu);
    }

    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, embedded_nul, sizeof(embedded_nul) - 1, &error),
           KEEL_LLVM_BRIDGE_INVALID_IR);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, NULL, 0, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, plain_ir, sizeof(plain_ir) - 1, &error),
           KEEL_LLVM_BRIDGE_INVALID_STATE);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, "", 0, &error), KEEL_LLVM_BRIDGE_OK);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    load_plain(cgu);
    STATUS(keel_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KEEL_LLVM_BRIDGE_INVALID_STATE);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, "", NULL, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, "unused.o", NULL, &error), KEEL_LLVM_BRIDGE_INVALID_STATE);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    load_plain(cgu);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, "unused.o", "unused.dwo", &error),
           KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    load_plain(cgu);
    make_path(missing, sizeof(missing), directory, "absent directory/output.o");
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, missing, NULL, &error), KEEL_LLVM_BRIDGE_IO_ERROR);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, bad_asm, sizeof(bad_asm) - 1, &error), KEEL_LLVM_BRIDGE_OK);
    make_path(missing, sizeof(missing), directory, "failed object.o");
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, missing, NULL, &error), KEEL_LLVM_BRIDGE_EMIT_FAILED);
    keel_llvm_bridge_cgu_destroy(cgu);
    CHECK(remove(missing) == 0);

#if defined(__linux__)
    cgu = create(&options);
    load_plain(cgu);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, "/dev/full", NULL, &error), KEEL_LLVM_BRIDGE_IO_ERROR);
    keel_llvm_bridge_cgu_destroy(cgu);
#endif
}

#ifdef _WIN32
static void test_coff_def_only(const char *directory, const char *existing_image, const char *object)
{
    char definition[4096], definition_arg[sizeof(definition) + sizeof("/def:")];
    char output[4096], import_library[4096];
    const char *args[] = {definition_arg, object, "/noentry", "/noimplib", "/subsystem:console"};
    keel_llvm_bridge_link_options link = {
        {KEEL_LLVM_BRIDGE_NATIVE, NULL}, KEEL_LLVM_BRIDGE_NATIVE_SHARED, output, args, 1
    };
    FILE *file;
    int length;

    make_path(definition, sizeof(definition), directory, "import only.def");
    make_path(output, sizeof(output), directory, "import only.dll");
    file = fopen(definition, "wb");
    CHECK(file != NULL);
    CHECK(fputs("LIBRARY bridge.dll\nEXPORTS\n  main\n", file) >= 0);
    CHECK(fclose(file) == 0);
    length = snprintf(definition_arg, sizeof(definition_arg), "/def:%s", definition);
    CHECK(length > 0 && (size_t)length < sizeof(definition_arg));

    make_path(import_library, sizeof(import_library), directory, "import only.lib");
    CHECK(remove(import_library) == 0 || errno == ENOENT);
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_LINK_FAILED);
    CHECK(fopen(output, "rb") == NULL && errno == ENOENT);
    CHECK(fopen(import_library, "rb") == NULL && errno == ENOENT);

    link.kind = KEEL_LLVM_BRIDGE_NATIVE_EXECUTABLE;
    link.output_path = existing_image;
    make_path(import_library, sizeof(import_library), directory, "native executable.lib");
    CHECK(remove(import_library) == 0 || errno == ENOENT);
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_LINK_FAILED);
    CHECK(file_contains(existing_image, "MZ", 2));
    CHECK(fopen(import_library, "rb") == NULL && errno == ENOENT);

    link.kind = KEEL_LLVM_BRIDGE_NATIVE_SHARED;
    link.output_path = output;
    link.argument_count = sizeof(args) / sizeof(args[0]);
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(file_contains(output, "MZ", 2));
    CHECK(remove(output) == 0);
    CHECK(remove(definition) == 0);
}
#endif

static void test_native(const char *directory, const char *sdk)
{
    keel_llvm_bridge_cgu_options options = native_options();
    keel_llvm_bridge_cgu *cgu = create(&options);
    keel_llvm_bridge_target_info info;
    char object[4096], output[4096], ir[2048], triple[256];
    const char *args[8];
    keel_llvm_bridge_link_options link = {
        {KEEL_LLVM_BRIDGE_NATIVE, NULL}, KEEL_LLVM_BRIDGE_NATIVE_EXECUTABLE, output, args, 1
    };
    int length;

    STATUS(keel_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(info.triple && *info.triple && info.data_layout && *info.data_layout);
    length = snprintf(triple, sizeof(triple), "%s", info.triple);
    CHECK(length > 0 && (size_t)length < sizeof(triple));
    length = snprintf(ir, sizeof(ir), "target triple = \"%s\"\ntarget datalayout = \"%s\"\n%s",
                      info.triple, info.data_layout, plain_ir);
    CHECK(length > 0 && (size_t)length < sizeof(ir));
    keel_llvm_bridge_cgu_destroy(cgu);

    options.target.triple = triple;
    options.codegen_opt_level = 2;
    cgu = create(&options);
    triple[0] = '\0';
    STATUS(keel_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(*info.triple);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, ir, (size_t)length, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(*info.triple && *info.data_layout);
    make_path(object, sizeof(object), directory, "native object.o");
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KEEL_LLVM_BRIDGE_OK);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KEEL_LLVM_BRIDGE_INVALID_STATE);
    keel_llvm_bridge_cgu_destroy(cgu);

    make_path(output, sizeof(output), directory, "native executable.exe");
    args[0] = object;
#if defined(__APPLE__)
    CHECK(sdk != NULL && *sdk);
    args[1] = "-syslibroot";
    args[2] = sdk;
    args[3] = "-lSystem";
    char stack_arg[4097] = "@";
    make_path(stack_arg + 1, sizeof(stack_arg) - 1, directory, "stack size.rsp");
    FILE *response = fopen(stack_arg + 1, "w");
    CHECK(response != NULL);
    CHECK(fputs("-stack_size 0x2000000\n", response) >= 0);
    CHECK(fclose(response) == 0);
    args[4] = stack_arg;
    link.argument_count = 5;
#elif defined(_WIN32)
    args[1] = "/entry:main";
    args[2] = "/subsystem:console";
    args[3] = "/nodefaultlib";
    link.argument_count = 4;
#else
    args[1] = "-e";
    args[2] = "main";
    args[3] = "-orphan-handling-backup";
    link.argument_count = 4;
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    args[3] = "-orphan-handling=error";
    /* ELF LLD requires two dashes for remarks options. One dash selects -o. */
    args[4] = "-opt-remarks-format";
    args[5] = "yaml";
    link.argument_count = 6;
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    args[4] = "--opt-remarks-format";
#endif
    (void)sdk;
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_OK);
#if defined(__APPLE__)
    CHECK(remove(stack_arg + 1) == 0);
    FILE *image = fopen(output, "rb");
    struct mach_header_64 header;
    CHECK(image && fread(&header, sizeof(header), 1, image) == 1);
    CHECK(header.magic == MH_MAGIC_64);
    uint64_t stacksize = 0;
    for (uint32_t i = 0; i < header.ncmds; ++i) {
        struct load_command cmd;
        CHECK(fread(&cmd, sizeof(cmd), 1, image) == 1);
        CHECK(cmd.cmdsize >= sizeof(cmd));
        if (cmd.cmd == LC_MAIN) {
            struct entry_point_command entry;
            CHECK(fseek(image, -(long)sizeof(cmd), SEEK_CUR) == 0);
            CHECK(fread(&entry, sizeof(entry), 1, image) == 1);
            stacksize = entry.stacksize;
            break;
        }
        CHECK(fseek(image, cmd.cmdsize - sizeof(cmd), SEEK_CUR) == 0);
    }
    CHECK(fclose(image) == 0);
    CHECK(stacksize == 33554432);

    /* Exercise the parser on a real executable without LLD pre-validating inputs. */
    const char *invalid[] = {
        "", "0x", "-0x2000000", "+0x2000000", " 0x2000000", "0x2000000g",
        "0", "0x2000001", "0x40004000", "0x10000000000000000",
    };
    const char *stack_args[] = {"-stack_size", "0x2000000"};
    CHECK(keel_macho_stack(output, stack_args, 2));
    for (size_t i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i) {
        stack_args[1] = invalid[i];
        CHECK(!keel_macho_stack(output, stack_args, 2));
    }
#elif defined(_WIN32)
    test_coff_def_only(directory, output, object);
#endif
    CHECK(remove(output) == 0);

    make_path(output, sizeof(output), directory, "native shared library");
    link.kind = KEEL_LLVM_BRIDGE_NATIVE_SHARED;
#if defined(__APPLE__)
    args[4] = "-install_name";
    args[5] = "@rpath/libbridge.dylib";
    /* A legacy backend response may still supply an executable stack size. */
    args[6] = "-stack_size";
    args[7] = "0x2000000";
    link.argument_count = 8;
#elif defined(_WIN32)
    args[1] = "/noentry";
    args[2] = "/noimplib";
    link.argument_count = 3;
#else
    link.argument_count = 1;
#endif
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_OK);
#if defined(__APPLE__)
    CHECK(file_contains(output, args[5], strlen(args[5]) + 1));
#endif
    CHECK(remove(output) == 0);

#if defined(_WIN32)
    link.target.triple = "x86_64-unknown-linux-gnu";
#else
    link.target.triple = "x86_64-pc-windows-msvc";
#endif
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET);
    link.target.triple = NULL;
#if defined(__APPLE__)
    args[0] = "-arch";
#elif defined(_WIN32)
    args[0] = "/MACHINE:ARM64";
#else
    args[0] = "-m";
#endif
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    args[0] = "missing-native-bridge-input.o";
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_LINK_FAILED);
    CHECK(remove(object) == 0);
}

static void test_split_dwarf(const char *directory, keel_llvm_bridge_target target)
{
    const char split_ir[] =
        "define i32 @f() !dbg !4 { ret i32 0, !dbg !7 }\n"
        "!llvm.dbg.cu = !{!0}\n"
        "!llvm.module.flags = !{!2, !3}\n"
        "!0 = distinct !DICompileUnit(language: DW_LANG_C, file: !1, producer: \"ABI test\", "
        "isOptimized: false, runtimeVersion: 0, splitDebugFilename: \"published.dwo\", "
        "emissionKind: FullDebug, dwoId: 17)\n"
        "!1 = !DIFile(filename: \"abi.c\", directory: \".\")\n"
        "!2 = !{i32 2, !\"Debug Info Version\", i32 3}\n"
        "!3 = !{i32 7, !\"Dwarf Version\", i32 5}\n"
        "!4 = distinct !DISubprogram(name: \"f\", scope: !1, file: !1, line: 1, "
        "type: !5, spFlags: DISPFlagDefinition, unit: !0)\n"
        "!5 = !DISubroutineType(types: !6)\n"
        "!6 = !{null}\n"
        "!7 = !DILocation(line: 1, column: 1, scope: !4)\n";
    keel_llvm_bridge_cgu_options options = native_options();
    keel_llvm_bridge_cgu *cgu;
    char name[] = "published.dwo";
    char object[4096], sidecar[4096];
    options.target = target;
    options.split_dwarf_name = name;
    cgu = create(&options);
    name[0] = '\0';
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KEEL_LLVM_BRIDGE_OK);
    make_path(object, sizeof(object), directory, "temporary split object.o");
    make_path(sidecar, sizeof(sidecar), directory, "temporary sidecar.dwo");
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, sidecar, &error), KEEL_LLVM_BRIDGE_OK);
    keel_llvm_bridge_cgu_destroy(cgu);
    CHECK(file_contains(object, "published.dwo", sizeof("published.dwo")));
    CHECK(!file_contains(object, "temporary sidecar.dwo", sizeof("temporary sidecar.dwo")));
    CHECK(file_contains(sidecar, ".debug_info.dwo", sizeof(".debug_info.dwo") - 1));
    CHECK(remove(object) == 0 && remove(sidecar) == 0);

    name[0] = 'p';
    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KEEL_LLVM_BRIDGE_OK);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KEEL_LLVM_BRIDGE_OK);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, object, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KEEL_LLVM_BRIDGE_OK);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, "", &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    keel_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KEEL_LLVM_BRIDGE_OK);
    make_path(sidecar, sizeof(sidecar), directory, "absent directory/sidecar.dwo");
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, sidecar, &error), KEEL_LLVM_BRIDGE_IO_ERROR);
    keel_llvm_bridge_cgu_destroy(cgu);
    CHECK(remove(object) == 0);

    options.split_dwarf_name = "different.dwo";
    cgu = create(&options);
    STATUS(keel_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KEEL_LLVM_BRIDGE_INVALID_IR);
    keel_llvm_bridge_cgu_destroy(cgu);
}

static void test_fatal_link(const char *directory, const char *wasm64_bitcode);

static void test_wasm(const char *directory, keel_llvm_bridge_target_kind target,
                      const char *wasm64_bitcode)
{
    char triple[32], object[4096], output[4096], response_arg[4097] = "@";
    const char *response_args[] = {response_arg};
    const char *args[] = {"--export=main", object};
    keel_llvm_bridge_cgu_options options = {{target, triple}, 3, 1, NULL};
    keel_llvm_bridge_link_options link = {
        {target, triple}, KEEL_LLVM_BRIDGE_WASM_STANDALONE, output, args, 2
    };
    keel_llvm_bridge_target_info info;
    keel_llvm_bridge_cgu *cgu;
    FILE *response;
    const char *name = target == KEEL_LLVM_BRIDGE_WASM32 ? "wasm32" : "wasm64";
    CHECK(snprintf(triple, sizeof(triple), "%s-unknown-unknown", name) > 0);
    cgu = create(&options);
    triple[0] = '\0';
    STATUS(keel_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(strncmp(info.triple, name, strlen(name)) == 0);
    CHECK(*info.data_layout);
    load_plain(cgu);
    make_path(object, sizeof(object), directory, "wasm input.o");
    make_path(output, sizeof(output), directory, "wasm linked.wasm");
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(strncmp(info.triple, name, strlen(name)) == 0);
    keel_llvm_bridge_cgu_destroy(cgu);
    triple[0] = 'w';

    make_path(response_arg + 1, sizeof(response_arg) - 1, directory, "wasm inputs.rsp");
    response = fopen(response_arg + 1, "w");
    CHECK(response != NULL);
    CHECK(fprintf(response, "--export main \"%s\"\n", object) > 0);
    CHECK(fclose(response) == 0);
    link.arguments = response_args;
    link.argument_count = 1;
    test_fatal_link(directory, wasm64_bitcode);
    STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(file_contains(output, "\0asm", 4));
    CHECK(file_contains(output, "main", 4));
    CHECK(!file_contains(output, "dylink.0", 8));
    CHECK(remove(output) == 0);

    response = fopen(response_arg + 1, "a");
    CHECK(response != NULL);
    CHECK(fputs("--output=wrong.wasm\n", response) >= 0);
    CHECK(fclose(response) == 0);
    STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(remove(response_arg + 1) == 0);

    link.arguments = args;
    link.argument_count = 2;
    link.kind = KEEL_LLVM_BRIDGE_WASM_LAYERED;
    STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(file_contains(output, "dylink.0", 8));
    CHECK(remove(output) == 0);

    link.target.triple = target == KEEL_LLVM_BRIDGE_WASM32 ? "wasm64-unknown-unknown"
                                                        : "wasm32-unknown-unknown";
    STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET);
    link.target.kind = target == KEEL_LLVM_BRIDGE_WASM32 ? KEEL_LLVM_BRIDGE_WASM64 : KEEL_LLVM_BRIDGE_WASM32;
    STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_LINK_FAILED);
    CHECK(remove(object) == 0);
}

static void test_fatal_link(const char *directory, const char *wasm64_bitcode)
{
    char output[4096];
    const char *args[] = {"--export=main", wasm64_bitcode};
    const keel_llvm_bridge_link_options link = {
        {KEEL_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"},
        KEEL_LLVM_BRIDGE_WASM_STANDALONE, output, args, 2
    };
    make_path(output, sizeof(output), directory, "failed link.wasm");
    STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_LINK_FAILED);
    CHECK(strstr(error.message, "wasm64") != NULL);
    (void)remove(output);
}

static void test_link_validation(void)
{
    const char *forbidden[] = {
        "-o", "-oother.wasm", "--output=other.wasm", "-orphan-handling=error", "-mwasm64",
        "--shared", "-relocatable", "@override.rsp", "--flavor=gnu", "--version", "-v",
        "--lto-emit-llvm", "--thinlto-index-only"
    };
    const char *plugin_output_modes[] = {
        "-plugin-opt=thinlto-index-only", "--plugin-opt=thinlto-index-only",
        "-plugin-opt=thinlto-index-only=prefix", "--plugin-opt=thinlto-index-only=prefix",
        "-plugin-opt=emit-llvm", "--plugin-opt=emit-llvm",
        "-plugin-opt=emit-asm", "--plugin-opt=emit-asm"
    };
    char long_argument[1024];
    const char *args[] = {"absent.o", NULL};
    keel_llvm_bridge_link_options link = {
        {KEEL_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"},
        KEEL_LLVM_BRIDGE_WASM_STANDALONE, "unused.wasm", args, 0
    };
    size_t i;

    STATUS(keel_llvm_bridge_link_native(NULL, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    link.argument_count = 2;
    STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    for (i = 0; i < sizeof(forbidden) / sizeof(forbidden[0]); ++i) {
        args[1] = forbidden[i];
        STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    }
    memset(long_argument, 'x', sizeof(long_argument));
    long_argument[0] = '@';
    long_argument[sizeof(long_argument) - 1] = '\0';
    args[1] = long_argument;
    CHECK(keel_llvm_bridge_link_wasm(&link, &error) == KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(error.message[sizeof(error.message) - 1] == '\0');

    for (i = 0; i < sizeof(plugin_output_modes) / sizeof(plugin_output_modes[0]); ++i) {
        args[1] = plugin_output_modes[i];
        STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    }
#if !defined(__APPLE__) && !defined(_WIN32)
    link.target.kind = KEEL_LLVM_BRIDGE_NATIVE;
    link.target.triple = NULL;
    link.kind = KEEL_LLVM_BRIDGE_NATIVE_EXECUTABLE;
    for (i = 0; i < sizeof(plugin_output_modes) / sizeof(plugin_output_modes[0]); ++i) {
        args[1] = plugin_output_modes[i];
        STATUS(keel_llvm_bridge_link_native(&link, &error), KEEL_LLVM_BRIDGE_INVALID_ARGUMENT);
    }
#endif
}

#ifndef _WIN32
struct small_stack_job {
    const char *directory;
    int ok;
};

static void *small_stack_o3_worker(void *arg)
{
    struct small_stack_job *job = (struct small_stack_job *)arg;
    keel_llvm_bridge_cgu_options opts = native_options();
    keel_llvm_bridge_error local_err;
    keel_llvm_bridge_cgu *cgu = NULL;
    char object[4096];
    size_t cap = 65536, pos = 0;
    char *ir = (char *)malloc(cap);
    int i, n;
    CHECK(ir != NULL);
    for (i = 0; i < 160; ++i) {
        if (i == 0)
            n = snprintf(ir + pos, cap - pos, "define internal i64 @chain_%d(i64 %%x) { ret i64 %%x }\n", i);
        else
            n = snprintf(ir + pos, cap - pos,
                         "define internal i64 @chain_%d(i64 %%x) { %%a = add i64 %%x, %d\n"
                         "  %%r = call i64 @chain_%d(i64 %%a)\n  ret i64 %%r }\n",
                         i, i, i - 1);
        CHECK(n > 0 && pos + (size_t)n < cap);
        pos += (size_t)n;
    }
    n = snprintf(ir + pos, cap - pos,
                 "define i32 @main() { %%v = call i64 @chain_159(i64 1)\n"
                 "  %%t = trunc i64 %%v to i32\n  ret i32 %%t }\n");
    CHECK(n > 0 && pos + (size_t)n < cap);
    pos += (size_t)n;

    opts.codegen_opt_level = 3;
    CHECK(keel_llvm_bridge_cgu_create(&opts, &cgu, &local_err) == KEEL_LLVM_BRIDGE_OK);
    CHECK(keel_llvm_bridge_cgu_load_ir(cgu, ir, pos, &local_err) == KEEL_LLVM_BRIDGE_OK);
    CHECK(keel_llvm_bridge_cgu_optimize(cgu, 3, &local_err) == KEEL_LLVM_BRIDGE_OK);
    make_path(object, sizeof(object), job->directory, "small stack o3.o");
    CHECK(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &local_err) == KEEL_LLVM_BRIDGE_OK);
    keel_llvm_bridge_cgu_destroy(cgu);
    CHECK(remove(object) == 0);
    free(ir);
    job->ok = 1;
    return NULL;
}

static void test_small_caller_stack_o3_stress(const char *directory)
{
    struct small_stack_job job;
    pthread_attr_t attr;
    pthread_t th;
    job.directory = directory;
    job.ok = 0;
    CHECK(pthread_attr_init(&attr) == 0);
    /* Simulate musl's 128 KiB default thread stack on the caller thread. */
    (void)pthread_attr_setstacksize(&attr, 128u * 1024u);
    CHECK(pthread_create(&th, &attr, small_stack_o3_worker, &job) == 0);
    CHECK(pthread_attr_destroy(&attr) == 0);
    CHECK(pthread_join(th, NULL) == 0 && job.ok == 1);
}
#endif

static void test_foreign_targets_and_layout_queries(void)
{
    const char *foreign_triples[] = {
        "riscv64-unknown-linux-gnu",
        "amdgcn-amd-amdhsa",
        "nvptx64-nvidia-cuda",
        "powerpc64le-unknown-linux-gnu",
        "s390x-ibm-linux-gnu",
        "hexagon-unknown-elf",
#if defined(__aarch64__) || defined(_M_ARM64)
        "x86_64-unknown-linux-gnu",
#else
        "aarch64-unknown-linux-gnu",
#endif
    };
    const char *layout_triples[] = {
        "x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu",
        "arm64-apple-darwin", "x86_64-pc-windows-msvc",
    };
    size_t i;

    for (i = 0; i < sizeof(foreign_triples) / sizeof(foreign_triples[0]); ++i) {
        const keel_llvm_bridge_cgu_options options = {
            {KEEL_LLVM_BRIDGE_NATIVE, foreign_triples[i]}, 0, 1, NULL
        };
        keel_llvm_bridge_cgu *cgu = NULL;
        STATUS(keel_llvm_bridge_cgu_create(&options, &cgu, &error),
               KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET);
        CHECK(cgu == NULL);
    }

    for (i = 0; i < sizeof(layout_triples) / sizeof(layout_triples[0]); ++i) {
        char canonical[256], offsets[128];
        uint64_t size, align;
        CHECK(keel_llvm_bridge_canonical_layout_target(
                  layout_triples[i], canonical, sizeof(canonical)) == KEEL_LLVM_BRIDGE_OK);
        CHECK(strstr(canonical, " 8 little") != NULL);
        STATUS(keel_llvm_bridge_layout_query(
                   layout_triples[i], "%Pair = type { i8, [15 x i8], i64 }", "%Pair",
                   &size, &align, offsets, sizeof(offsets), &error), KEEL_LLVM_BRIDGE_OK);
        CHECK(size == 24 && align == 8 && strcmp(offsets, "[0,1,16]") == 0);
    }
}

#ifndef _WIN32
static void test_worker_self_exec(const char *directory)
{
    const keel_llvm_bridge_cgu_options options = {
        {KEEL_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"}, 0, 1, NULL
    };
    char object[4096], output[4096];
    const char *args[] = {"--export=main", object};
    const keel_llvm_bridge_link_options link = {
        options.target, KEEL_LLVM_BRIDGE_WASM_STANDALONE, output, args, 2
    };
    keel_llvm_bridge_cgu *cgu;

    make_path(object, sizeof(object), directory, "worker self-exec.o");
    make_path(output, sizeof(output), directory, "worker self-exec.wasm");
    CHECK(setenv("KOVA_LLVM_BRIDGE_WORKER_EXE", "/dev/null", 1) == 0);
    cgu = create(&options);
    load_plain(cgu);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error),
           KEEL_LLVM_BRIDGE_INTERNAL_ERROR);
    CHECK(strstr(error.message, "cannot start LLVM bridge worker") != NULL);
    keel_llvm_bridge_cgu_destroy(cgu);
    CHECK(unsetenv("KOVA_LLVM_BRIDGE_WORKER_EXE") == 0);

#if defined(__linux__)
    struct statvfs mount;
    /* Typical Linux hosts provide writable temporary storage mounted noexec. */
    if (statvfs("/dev/shm", &mount) == 0 && (mount.f_flag & ST_NOEXEC) &&
        access("/dev/shm", W_OK | X_OK) == 0) {
        CHECK(setenv("TMPDIR", "/dev/shm", 1) == 0);
    }
#endif
    cgu = create(&options);
    load_plain(cgu);
    STATUS(keel_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KEEL_LLVM_BRIDGE_OK);
    keel_llvm_bridge_cgu_destroy(cgu);
    STATUS(keel_llvm_bridge_link_wasm(&link, &error), KEEL_LLVM_BRIDGE_OK);
    CHECK(file_contains(output, "\0asm", 4) && file_contains(output, "main", 4));
    CHECK(remove(object) == 0 && remove(output) == 0);
}
#endif

int main(int argc, char **argv)
{
    const keel_llvm_bridge_target split_targets[] = {
#if defined(__aarch64__) || defined(_M_ARM64)
        {KEEL_LLVM_BRIDGE_NATIVE, "aarch64-unknown-linux-gnu"},
        {KEEL_LLVM_BRIDGE_NATIVE, "aarch64-pc-windows-msvc"},
#else
        {KEEL_LLVM_BRIDGE_NATIVE, "x86_64-unknown-linux-gnu"},
        {KEEL_LLVM_BRIDGE_NATIVE, "x86_64-pc-windows-msvc"},
#endif
        {KEEL_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"},
        {KEEL_LLVM_BRIDGE_WASM64, "wasm64-unknown-unknown"},
    };
    size_t i;

    if (argc == 3 && strcmp(argv[1], "__internal_llvm_worker") == 0)
        return (int)keel_llvm_bridge_worker_entry(argv[2]);

    if (argc == 3 && strcmp(argv[1], "--emit-worker-object") == 0) {
        const keel_llvm_bridge_cgu_options options = native_options();
        keel_llvm_bridge_cgu *cgu = create(&options);
        load_plain(cgu);
        STATUS(keel_llvm_bridge_cgu_emit_object(cgu, argv[2], NULL, &error), KEEL_LLVM_BRIDGE_OK);
        keel_llvm_bridge_cgu_destroy(cgu);
        return 0;
    }

    CHECK(argc == 2 || argc == 3);
    const char *directory = argv[1];
    const keel_llvm_bridge_cgu_options wasm64 = {split_targets[3], 0, 1, NULL};
    keel_llvm_bridge_cgu *fixture = NULL;
    const keel_llvm_bridge_status wasm_status = keel_llvm_bridge_cgu_create(&wasm64, &fixture, &error);
    const int has_wasm = wasm_status != KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET;
    char wasm64_bitcode[4096];
    if (has_wasm) {
        check_status(wasm_status, KEEL_LLVM_BRIDGE_OK, __LINE__);
        load_plain(fixture);
        make_path(wasm64_bitcode, sizeof(wasm64_bitcode), directory, "wasm64 input.bc");
        STATUS(keel_llvm_bridge_cgu_emit_bitcode(fixture, wasm64_bitcode, 0, &error), KEEL_LLVM_BRIDGE_OK);
        keel_llvm_bridge_cgu_destroy(fixture);
    }
#if defined(__x86_64__) || defined(_M_X64)
    test_x86_target();
#endif
    test_frame_sizes(has_wasm);
    test_lifecycle(directory, has_wasm);
    test_module_builder(directory);
    if (has_wasm) {
        test_fatal_emission(directory);
        test_fatal_link(directory, wasm64_bitcode);
    }
    test_native(directory, argc == 3 ? argv[2] : NULL);
    test_coff_o0_dead_code(directory, split_targets[1]);
    const size_t split_count = has_wasm ? sizeof(split_targets) / sizeof(split_targets[0]) : 2;
    for (i = 0; i < split_count; ++i)
        test_split_dwarf(directory, split_targets[i]);
    if (has_wasm) {
        test_wasm(directory, KEEL_LLVM_BRIDGE_WASM32, wasm64_bitcode);
        test_wasm(directory, KEEL_LLVM_BRIDGE_WASM64, wasm64_bitcode);
        CHECK(remove(wasm64_bitcode) == 0);
    }
#ifndef _WIN32
    test_small_caller_stack_o3_stress(directory);
    if (has_wasm)
        test_worker_self_exec(directory);
#endif
    test_foreign_targets_and_layout_queries();
    test_link_validation();
    return 0;
}
