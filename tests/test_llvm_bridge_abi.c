#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#elif !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "llvm_bridge.h"

#if defined(__APPLE__)
#include <mach-o/loader.h>
#include <stdbool.h>
extern bool kova_macho_stack(const char *path, const char *const *args, size_t count);
#endif
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef _WIN32
#include <pthread.h>
#include <sys/wait.h>
#include <unistd.h>
#endif
#if defined(__linux__)
#include <sys/statvfs.h>
#include <unistd.h>
#endif

#if KOVA_LLVM_BRIDGE_ABI_VERSION != 1
#error This regression exercises LLVM bridge ABI v1.
#endif

static const char plain_ir[] = "define i32 @main() { ret i32 0 }\n";
static kova_llvm_bridge_error error;

static kova_llvm_bridge_status test_link_call(int is_wasm, const kova_llvm_bridge_link_options *opts,
                                              kova_llvm_bridge_error *err)
{
#ifdef _WIN32
    return is_wasm ? kova_llvm_bridge_link_wasm(opts, err) : kova_llvm_bridge_link_native(opts, err);
#else
    /* LLD has non-reentrant global state; isolate each test link in the single-threaded harness. */
    int pfd[2];
    if (pipe(pfd) != 0) return KOVA_LLVM_BRIDGE_IO_ERROR;
    pid_t pid = fork();
    if (pid < 0) { close(pfd[0]); close(pfd[1]); return KOVA_LLVM_BRIDGE_INTERNAL_ERROR; }
    if (pid == 0) {
        close(pfd[0]);
        dup2(pfd[1], STDERR_FILENO);
        close(pfd[1]);
        kova_llvm_bridge_error ce;
        memset(&ce, 0, sizeof(ce));
        kova_llvm_bridge_status st = is_wasm ? kova_llvm_bridge_link_wasm(opts, &ce)
                                             : kova_llvm_bridge_link_native(opts, &ce);
        if (st != KOVA_LLVM_BRIDGE_OK && ce.message[0]) fprintf(stderr, "%s\n", ce.message);
        fflush(stderr);
        _exit(st == KOVA_LLVM_BRIDGE_OK ? 0 : (64 + st));
    }
    close(pfd[1]);
    char diag[512];
    size_t got = 0;
    ssize_t n;
    while (got + 1 < sizeof(diag) && (n = read(pfd[0], diag + got, sizeof(diag) - 1 - got)) > 0) got += (size_t)n;
    diag[got] = '\0';
    close(pfd[0]);
    int ws = 0;
    while (waitpid(pid, &ws, 0) < 0 && errno == EINTR) {}
    if (WIFEXITED(ws) && WEXITSTATUS(ws) == 0) {
        if (err) err->message[0] = '\0';
        return KOVA_LLVM_BRIDGE_OK;
    }
    if (err) {
        strncpy(err->message, diag, sizeof(err->message) - 1);
        err->message[sizeof(err->message) - 1] = '\0';
    }
    return (WIFEXITED(ws) && WEXITSTATUS(ws) > 64 && WEXITSTATUS(ws) < 80)
        ? (WEXITSTATUS(ws) - 64) : KOVA_LLVM_BRIDGE_LINK_FAILED;
#endif
}
#define kova_llvm_bridge_link_native(opts, err) test_link_call(0, (opts), (err))
#define kova_llvm_bridge_link_wasm(opts, err) test_link_call(1, (opts), (err))

static void phase(const char *name)
{
    fprintf(stderr, "[abi-test] %s\n", name);
    fflush(stderr);
}

#define CHECK(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "line %d: %s\n", __LINE__, #condition); \
        exit(1); \
    } \
} while (0)

static void check_status(kova_llvm_bridge_status got, kova_llvm_bridge_status expected, int line)
{
    if (got != expected || !memchr(error.message, '\0', sizeof(error.message)) ||
        (got == KOVA_LLVM_BRIDGE_OK) != (error.message[0] == '\0')) {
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

static kova_llvm_bridge_cgu *create(const kova_llvm_bridge_cgu_options *options)
{
    kova_llvm_bridge_cgu *cgu = NULL;
    STATUS(kova_llvm_bridge_cgu_create(options, &cgu, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(cgu != NULL);
    return cgu;
}

static kova_llvm_bridge_cgu_options native_options(void)
{
    kova_llvm_bridge_cgu_options options = {{KOVA_LLVM_BRIDGE_NATIVE, NULL}, 0, 1, NULL};
    return options;
}

static void load_plain(kova_llvm_bridge_cgu *cgu)
{
    size_t length = sizeof(plain_ir) - 1;
    char *bytes = malloc(length);
    CHECK(bytes != NULL);
    memcpy(bytes, plain_ir, length);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, bytes, length, &error), KOVA_LLVM_BRIDGE_OK);
    free(bytes);
}

static void test_coroutine_passes(void)
{
    const char valid_ir[] =
        "define i32 @main() !keel.frame.owner !0 { ret i32 0 }\n"
        "!0 = !{!\"frame.sl\"}\n";
    const char malformed_ir[] = "define i32 @broken() { ret i32 }\n";
    kova_llvm_bridge_cgu_options options = native_options();
    kova_llvm_bridge_cgu *cgu = create(&options);

    STATUS(kova_llvm_bridge_cgu_run_coroutine_passes(cgu, &error),
           KOVA_LLVM_BRIDGE_INVALID_STATE);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, malformed_ir, sizeof(malformed_ir) - 1, &error),
           KOVA_LLVM_BRIDGE_INVALID_IR);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, valid_ir, sizeof(valid_ir) - 1, &error),
           KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_run_coroutine_passes(cgu, &error), KOVA_LLVM_BRIDGE_OK);
    kova_llvm_bridge_cgu_destroy(cgu);
}

static void test_coff_o0_dead_code(const char *directory, kova_llvm_bridge_target target)
{
    const char ir[] = "declare void @unused_coff_dependency()\n"
                      "define internal void @dead() { call void @unused_coff_dependency()\n ret void }\n"
                      "define void @public_coff_entry() { ret void }\n";
    const kova_llvm_bridge_cgu_options options = {target, 0, 1, NULL};
    kova_llvm_bridge_cgu *cgu = create(&options);
    char inspected[4096], object[4096];
    make_path(inspected, sizeof(inspected), directory, "coff inspect.ll");
    make_path(object, sizeof(object), directory, "coff strip.o");
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, ir, sizeof(ir) - 1, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, inspected, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(file_contains(inspected, "@dead()", sizeof("@dead()") - 1));
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(!file_contains(object, "unused_coff_dependency", sizeof("unused_coff_dependency") - 1));
    CHECK(file_contains(object, "public_coff_entry", sizeof("public_coff_entry") - 1));
    CHECK(remove(inspected) == 0 && remove(object) == 0);
    kova_llvm_bridge_cgu_destroy(cgu);
}

#if defined(__x86_64__) || defined(_M_X64)
static void test_x86_target(void)
{
    const kova_llvm_bridge_cgu_options options = {
        {KOVA_LLVM_BRIDGE_NATIVE, "x86_64-unknown-linux-gnu"}, 0, 1, NULL
    };
    kova_llvm_bridge_cgu *cgu = create(&options);
    kova_llvm_bridge_target_info info;
    STATUS(kova_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(strcmp(info.triple, options.target.triple) == 0 && *info.data_layout);
    kova_llvm_bridge_cgu_destroy(cgu);
}
#endif

static void test_fatal_emission(const char *directory)
{
    const char ir[] = "declare void @llvm.x86.sse2.pause()\n"
                      "define void @f() { call void @llvm.x86.sse2.pause()\n ret void }\n";
    kova_llvm_bridge_cgu_options options = {
        {KOVA_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"}, 0, 0, NULL
    };
    char object[4096];
    make_path(object, sizeof(object), directory, "failed emission.o");
#ifndef _WIN32
    /* libkova_llvm_bridge is pure in-process; isolate fatal LLVM abort in the test harness. */
    int pfd[2];
    CHECK(pipe(pfd) == 0);
    pid_t pid = fork();
    CHECK(pid >= 0);
    if (pid == 0) {
        close(pfd[0]);
        dup2(pfd[1], STDERR_FILENO);
        close(pfd[1]);
        kova_llvm_bridge_cgu *cgu = create(&options);
        STATUS(kova_llvm_bridge_cgu_load_ir(cgu, ir, sizeof(ir) - 1, &error), KOVA_LLVM_BRIDGE_OK);
        kova_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error);
        if (error.message[0]) fprintf(stderr, "%s\n", error.message);
        fflush(stderr);
        _exit(0);
    }
    close(pfd[1]);
    char diag[4096];
    size_t got = 0;
    ssize_t n;
    while (got + 1 < sizeof(diag) && (n = read(pfd[0], diag + got, sizeof(diag) - 1 - got)) > 0) got += (size_t)n;
    diag[got] = '\0';
    close(pfd[0]);
    int ws = 0;
    CHECK(waitpid(pid, &ws, 0) == pid);
    CHECK(WIFSIGNALED(ws) || (WIFEXITED(ws) && WEXITSTATUS(ws) != 0));
    CHECK(strstr(diag, "llvm.x86.sse2.pause") != NULL);
#endif
    (void)remove(object);
}

static void test_lifecycle(const char *directory, int has_wasm)
{
    kova_llvm_bridge_cgu_options options = native_options();
    kova_llvm_bridge_target_info info = {"old triple", "old layout"};
    kova_llvm_bridge_cgu *cgu = create(&options);
    kova_llvm_bridge_cgu *out = cgu;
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

    STATUS(kova_llvm_bridge_cgu_create(NULL, &out, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(out == NULL);
    STATUS(kova_llvm_bridge_cgu_create(&options, NULL, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(kova_llvm_bridge_cgu_get_target_info(NULL, &info, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(info.triple == NULL && info.data_layout == NULL);
    STATUS(kova_llvm_bridge_cgu_get_target_info(cgu, NULL, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(kova_llvm_bridge_cgu_load_ir(NULL, plain_ir, sizeof(plain_ir) - 1, &error),
           KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(kova_llvm_bridge_cgu_emit_object(NULL, "unused.o", NULL, &error),
           KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, "unused.o", NULL, &error), KOVA_LLVM_BRIDGE_INVALID_STATE);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, plain_ir, sizeof(plain_ir) - 1, &error),
           KOVA_LLVM_BRIDGE_INVALID_STATE);
    kova_llvm_bridge_cgu_destroy(cgu);
    /* The handle was released. NULL can be passed repeatedly. */
    cgu = NULL;
    kova_llvm_bridge_cgu_destroy(cgu);
    kova_llvm_bridge_cgu_destroy(cgu);

    options.codegen_opt_level = 1;
    STATUS(kova_llvm_bridge_cgu_create(&options, &out, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(out == NULL);
    options.codegen_opt_level = 3;
    options.position_independent = 2;
    STATUS(kova_llvm_bridge_cgu_create(&options, &out, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    options.position_independent = 1;
    options.split_dwarf_name = "";
    STATUS(kova_llvm_bridge_cgu_create(&options, &out, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    options.split_dwarf_name = NULL;
    options.target.kind = 0;
    STATUS(kova_llvm_bridge_cgu_create(&options, &out, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    options.target.kind = KOVA_LLVM_BRIDGE_WASM64;
    STATUS(kova_llvm_bridge_cgu_create(&options, &out, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    options.target.triple = "wasm32-unknown-unknown";
    STATUS(kova_llvm_bridge_cgu_create(&options, &out, &error), KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET);
    if (!has_wasm) {
        options.target.kind = KOVA_LLVM_BRIDGE_WASM32;
        STATUS(kova_llvm_bridge_cgu_create(&options, &out, &error), KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET);
    }
    options.target.kind = KOVA_LLVM_BRIDGE_NATIVE;
    options.target.triple = "aarch64-apple-darwin";
    options.split_dwarf_name = "unsupported.dwo";
    STATUS(kova_llvm_bridge_cgu_create(&options, &out, &error), KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET);

    options = native_options();
    for (i = 0; i < sizeof(invalid_ir) / sizeof(invalid_ir[0]); ++i) {
        cgu = create(&options);
        STATUS(kova_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KOVA_LLVM_BRIDGE_OK);
        STATUS(kova_llvm_bridge_cgu_load_ir(cgu, invalid_ir[i], strlen(invalid_ir[i]), &error),
               KOVA_LLVM_BRIDGE_INVALID_IR);
        STATUS(kova_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KOVA_LLVM_BRIDGE_INVALID_STATE);
        CHECK(info.triple == NULL && info.data_layout == NULL);
        CHECK(kova_llvm_bridge_cgu_load_ir(cgu, plain_ir, sizeof(plain_ir) - 1, NULL) ==
              KOVA_LLVM_BRIDGE_INVALID_STATE);
        kova_llvm_bridge_cgu_destroy(cgu);
    }

    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, embedded_nul, sizeof(embedded_nul) - 1, &error),
           KOVA_LLVM_BRIDGE_INVALID_IR);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, NULL, 0, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, plain_ir, sizeof(plain_ir) - 1, &error),
           KOVA_LLVM_BRIDGE_INVALID_STATE);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, "", 0, &error), KOVA_LLVM_BRIDGE_OK);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    load_plain(cgu);
    STATUS(kova_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KOVA_LLVM_BRIDGE_INVALID_STATE);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, "", NULL, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, "unused.o", NULL, &error), KOVA_LLVM_BRIDGE_INVALID_STATE);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    load_plain(cgu);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, "unused.o", "unused.dwo", &error),
           KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    load_plain(cgu);
    make_path(missing, sizeof(missing), directory, "absent directory/output.o");
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, missing, NULL, &error), KOVA_LLVM_BRIDGE_IO_ERROR);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, bad_asm, sizeof(bad_asm) - 1, &error), KOVA_LLVM_BRIDGE_OK);
    make_path(missing, sizeof(missing), directory, "failed object.o");
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, missing, NULL, &error), KOVA_LLVM_BRIDGE_EMIT_FAILED);
    kova_llvm_bridge_cgu_destroy(cgu);
    CHECK(remove(missing) == 0);

#if defined(__linux__)
    cgu = create(&options);
    load_plain(cgu);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, "/dev/full", NULL, &error), KOVA_LLVM_BRIDGE_IO_ERROR);
    kova_llvm_bridge_cgu_destroy(cgu);
#endif
}

#ifdef _WIN32
static void test_coff_def_only(const char *directory, const char *existing_image, const char *object)
{
    char definition[4096], definition_arg[sizeof(definition) + sizeof("/def:")];
    char output[4096], import_library[4096];
    const char *args[] = {definition_arg, object, "/noentry", "/noimplib", "/subsystem:console"};
    kova_llvm_bridge_link_options link = {
        {KOVA_LLVM_BRIDGE_NATIVE, NULL}, KOVA_LLVM_BRIDGE_NATIVE_SHARED, output, args, 1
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
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_LINK_FAILED);
    CHECK(fopen(output, "rb") == NULL && errno == ENOENT);
    CHECK(fopen(import_library, "rb") == NULL && errno == ENOENT);

    link.kind = KOVA_LLVM_BRIDGE_NATIVE_EXECUTABLE;
    link.output_path = existing_image;
    make_path(import_library, sizeof(import_library), directory, "native executable.lib");
    CHECK(remove(import_library) == 0 || errno == ENOENT);
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_LINK_FAILED);
    CHECK(file_contains(existing_image, "MZ", 2));
    CHECK(fopen(import_library, "rb") == NULL && errno == ENOENT);

    link.kind = KOVA_LLVM_BRIDGE_NATIVE_SHARED;
    link.output_path = output;
    link.argument_count = sizeof(args) / sizeof(args[0]);
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(file_contains(output, "MZ", 2));
    CHECK(remove(output) == 0);
    CHECK(remove(definition) == 0);
}
#endif

static void test_native(const char *directory, const char *sdk)
{
    kova_llvm_bridge_cgu_options options = native_options();
    kova_llvm_bridge_cgu *cgu = create(&options);
    kova_llvm_bridge_target_info info;
    char object[4096], output[4096], ir[2048], triple[256];
    const char *args[8];
    kova_llvm_bridge_link_options link = {
        {KOVA_LLVM_BRIDGE_NATIVE, NULL}, KOVA_LLVM_BRIDGE_NATIVE_EXECUTABLE, output, args, 1
    };
    int length;

    STATUS(kova_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(info.triple && *info.triple && info.data_layout && *info.data_layout);
    length = snprintf(triple, sizeof(triple), "%s", info.triple);
    CHECK(length > 0 && (size_t)length < sizeof(triple));
    length = snprintf(ir, sizeof(ir), "target triple = \"%s\"\ntarget datalayout = \"%s\"\n%s",
                      info.triple, info.data_layout, plain_ir);
    CHECK(length > 0 && (size_t)length < sizeof(ir));
    kova_llvm_bridge_cgu_destroy(cgu);

    options.target.triple = triple;
    options.codegen_opt_level = 2;
    cgu = create(&options);
    triple[0] = '\0';
    STATUS(kova_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(*info.triple);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, ir, (size_t)length, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(*info.triple && *info.data_layout);
    make_path(object, sizeof(object), directory, "native object.o");
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KOVA_LLVM_BRIDGE_INVALID_STATE);
    kova_llvm_bridge_cgu_destroy(cgu);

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
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    args[3] = "-orphan-handling=error";
    /* ELF LLD requires two dashes for remarks options. One dash selects -o. */
    args[4] = "-opt-remarks-format";
    args[5] = "yaml";
    link.argument_count = 6;
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    args[4] = "--opt-remarks-format";
#endif
    (void)sdk;
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_OK);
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
    CHECK(kova_macho_stack(output, stack_args, 2));
    for (size_t i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i) {
        stack_args[1] = invalid[i];
        CHECK(!kova_macho_stack(output, stack_args, 2));
    }
#elif defined(_WIN32)
    test_coff_def_only(directory, output, object);
#endif
    CHECK(remove(output) == 0);

    make_path(output, sizeof(output), directory, "native shared library");
    link.kind = KOVA_LLVM_BRIDGE_NATIVE_SHARED;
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
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_OK);
#if defined(__APPLE__)
    CHECK(file_contains(output, args[5], strlen(args[5]) + 1));
#endif
    CHECK(remove(output) == 0);

#if defined(_WIN32)
    link.target.triple = "x86_64-unknown-linux-gnu";
#else
    link.target.triple = "x86_64-pc-windows-msvc";
#endif
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET);
    link.target.triple = NULL;
#if defined(__APPLE__)
    args[0] = "-arch";
#elif defined(_WIN32)
    args[0] = "/MACHINE:ARM64";
#else
    args[0] = "-m";
#endif
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    args[0] = "missing-native-bridge-input.o";
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_LINK_FAILED);
    CHECK(remove(object) == 0);
}

static void test_split_dwarf(const char *directory, kova_llvm_bridge_target target)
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
    kova_llvm_bridge_cgu_options options = native_options();
    kova_llvm_bridge_cgu *cgu;
    char name[] = "published.dwo";
    char object[4096], sidecar[4096];
    options.target = target;
    options.split_dwarf_name = name;
    cgu = create(&options);
    name[0] = '\0';
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KOVA_LLVM_BRIDGE_OK);
    make_path(object, sizeof(object), directory, "temporary split object.o");
    make_path(sidecar, sizeof(sidecar), directory, "temporary sidecar.dwo");
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, sidecar, &error), KOVA_LLVM_BRIDGE_OK);
    kova_llvm_bridge_cgu_destroy(cgu);
    CHECK(file_contains(object, "published.dwo", sizeof("published.dwo")));
    CHECK(!file_contains(object, "temporary sidecar.dwo", sizeof("temporary sidecar.dwo")));
    CHECK(file_contains(sidecar, ".debug_info.dwo", sizeof(".debug_info.dwo") - 1));
    CHECK(remove(object) == 0 && remove(sidecar) == 0);

    name[0] = 'p';
    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, object, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, "", &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    kova_llvm_bridge_cgu_destroy(cgu);

    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KOVA_LLVM_BRIDGE_OK);
    make_path(sidecar, sizeof(sidecar), directory, "absent directory/sidecar.dwo");
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, sidecar, &error), KOVA_LLVM_BRIDGE_IO_ERROR);
    kova_llvm_bridge_cgu_destroy(cgu);
    CHECK(remove(object) == 0);

    options.split_dwarf_name = "different.dwo";
    cgu = create(&options);
    STATUS(kova_llvm_bridge_cgu_load_ir(cgu, split_ir, sizeof(split_ir) - 1, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
    kova_llvm_bridge_cgu_destroy(cgu);
}

static void test_fatal_link(const char *directory, const char *wasm64_bitcode);

static void test_wasm(const char *directory, kova_llvm_bridge_target_kind target,
                      const char *wasm64_bitcode)
{
    char triple[32], object[4096], output[4096], response_arg[4097] = "@";
    const char *response_args[] = {response_arg};
    const char *args[] = {"--export=main", object};
    kova_llvm_bridge_cgu_options options = {{target, triple}, 3, 1, NULL};
    kova_llvm_bridge_link_options link = {
        {target, triple}, KOVA_LLVM_BRIDGE_WASM_STANDALONE, output, args, 2
    };
    kova_llvm_bridge_target_info info;
    kova_llvm_bridge_cgu *cgu;
    FILE *response;
    const char *name = target == KOVA_LLVM_BRIDGE_WASM32 ? "wasm32" : "wasm64";
    CHECK(snprintf(triple, sizeof(triple), "%s-unknown-unknown", name) > 0);
    cgu = create(&options);
    triple[0] = '\0';
    STATUS(kova_llvm_bridge_cgu_get_target_info(cgu, &info, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(strncmp(info.triple, name, strlen(name)) == 0);
    CHECK(*info.data_layout);
    load_plain(cgu);
    make_path(object, sizeof(object), directory, "wasm input.o");
    make_path(output, sizeof(output), directory, "wasm linked.wasm");
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(strncmp(info.triple, name, strlen(name)) == 0);
    kova_llvm_bridge_cgu_destroy(cgu);
    triple[0] = 'w';
    for (uint32_t level = 4; level <= 5; ++level) {
        options.codegen_opt_level = level;
        cgu = create(&options);
        load_plain(cgu);
        STATUS(kova_llvm_bridge_cgu_optimize(cgu, 6, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
        STATUS(kova_llvm_bridge_cgu_optimize(cgu, level, &error), KOVA_LLVM_BRIDGE_OK);
        STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, output, &error), KOVA_LLVM_BRIDGE_OK);
        CHECK(file_contains(output, "optsize", 7));
        CHECK(file_contains(output, "minsize", 7) == (level == 5));
        CHECK(remove(output) == 0);
        kova_llvm_bridge_cgu_destroy(cgu);
    }
    options.codegen_opt_level = 3;

    make_path(response_arg + 1, sizeof(response_arg) - 1, directory, "wasm inputs.rsp");
    response = fopen(response_arg + 1, "w");
    CHECK(response != NULL);
    CHECK(fprintf(response, "--export main \"%s\"\n", object) > 0);
    CHECK(fclose(response) == 0);
    link.arguments = response_args;
    link.argument_count = 1;
    test_fatal_link(directory, wasm64_bitcode);
    STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(file_contains(output, "\0asm", 4));
    CHECK(file_contains(output, "main", 4));
    CHECK(!file_contains(output, "dylink.0", 8));
    CHECK(remove(output) == 0);

    response = fopen(response_arg + 1, "a");
    CHECK(response != NULL);
    CHECK(fputs("--output=wrong.wasm\n", response) >= 0);
    CHECK(fclose(response) == 0);
    STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(remove(response_arg + 1) == 0);

    link.arguments = args;
    link.argument_count = 2;
    link.kind = KOVA_LLVM_BRIDGE_WASM_LAYERED;
    STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(file_contains(output, "dylink.0", 8));
    CHECK(remove(output) == 0);

    link.target.triple = target == KOVA_LLVM_BRIDGE_WASM32 ? "wasm64-unknown-unknown"
                                                        : "wasm32-unknown-unknown";
    STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET);
    link.target.kind = target == KOVA_LLVM_BRIDGE_WASM32 ? KOVA_LLVM_BRIDGE_WASM64 : KOVA_LLVM_BRIDGE_WASM32;
    STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_LINK_FAILED);
    CHECK(remove(object) == 0);
}

static void test_fatal_link(const char *directory, const char *wasm64_bitcode)
{
    char output[4096];
    const char *args[] = {"--export=main", wasm64_bitcode};
    const kova_llvm_bridge_link_options link = {
        {KOVA_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"},
        KOVA_LLVM_BRIDGE_WASM_STANDALONE, output, args, 2
    };
    make_path(output, sizeof(output), directory, "failed link.wasm");
#ifndef _WIN32
    /* libkova_llvm_bridge is pure in-process; isolate fatal LLD exit in the test harness. */
    int pfd[2];
    CHECK(pipe(pfd) == 0);
    pid_t pid = fork();
    CHECK(pid >= 0);
    if (pid == 0) {
        close(pfd[0]);
        dup2(pfd[1], STDERR_FILENO);
        close(pfd[1]);
        kova_llvm_bridge_status st = kova_llvm_bridge_link_wasm(&link, &error);
        if (error.message[0]) fprintf(stderr, "%s\n", error.message);
        fflush(stderr);
        _exit(st == KOVA_LLVM_BRIDGE_LINK_FAILED ? 42 : 0);
    }
    close(pfd[1]);
    char diag[4096];
    size_t got = 0;
    ssize_t n;
    while (got + 1 < sizeof(diag) && (n = read(pfd[0], diag + got, sizeof(diag) - 1 - got)) > 0) got += (size_t)n;
    diag[got] = '\0';
    close(pfd[0]);
    int ws = 0;
    CHECK(waitpid(pid, &ws, 0) == pid);
    CHECK(WIFSIGNALED(ws) || (WIFEXITED(ws) && WEXITSTATUS(ws) != 0));
    CHECK(strstr(diag, "wasm64") != NULL);
#endif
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
    kova_llvm_bridge_link_options link = {
        {KOVA_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"},
        KOVA_LLVM_BRIDGE_WASM_STANDALONE, "unused.wasm", args, 0
    };
    size_t i;

    STATUS(kova_llvm_bridge_link_native(NULL, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    link.argument_count = 2;
    STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    for (i = 0; i < sizeof(forbidden) / sizeof(forbidden[0]); ++i) {
        args[1] = forbidden[i];
        STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    }
    memset(long_argument, 'x', sizeof(long_argument));
    long_argument[0] = '@';
    long_argument[sizeof(long_argument) - 1] = '\0';
    args[1] = long_argument;
    CHECK(kova_llvm_bridge_link_wasm(&link, &error) == KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(error.message[sizeof(error.message) - 1] == '\0');

    for (i = 0; i < sizeof(plugin_output_modes) / sizeof(plugin_output_modes[0]); ++i) {
        args[1] = plugin_output_modes[i];
        STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    }
#if !defined(__APPLE__) && !defined(_WIN32)
    link.target.kind = KOVA_LLVM_BRIDGE_NATIVE;
    link.target.triple = NULL;
    link.kind = KOVA_LLVM_BRIDGE_NATIVE_EXECUTABLE;
    for (i = 0; i < sizeof(plugin_output_modes) / sizeof(plugin_output_modes[0]); ++i) {
        args[1] = plugin_output_modes[i];
        STATUS(kova_llvm_bridge_link_native(&link, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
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
    kova_llvm_bridge_cgu_options opts = native_options();
    kova_llvm_bridge_error local_err;
    kova_llvm_bridge_cgu *cgu = NULL;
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
    CHECK(kova_llvm_bridge_cgu_create(&opts, &cgu, &local_err) == KOVA_LLVM_BRIDGE_OK);
    CHECK(kova_llvm_bridge_cgu_load_ir(cgu, ir, pos, &local_err) == KOVA_LLVM_BRIDGE_OK);
    CHECK(kova_llvm_bridge_cgu_optimize(cgu, 3, &local_err) == KOVA_LLVM_BRIDGE_OK);
    make_path(object, sizeof(object), job->directory, "small stack o3.o");
    CHECK(kova_llvm_bridge_cgu_emit_object(cgu, object, NULL, &local_err) == KOVA_LLVM_BRIDGE_OK);
    kova_llvm_bridge_cgu_destroy(cgu);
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
        const kova_llvm_bridge_cgu_options options = {
            {KOVA_LLVM_BRIDGE_NATIVE, foreign_triples[i]}, 0, 1, NULL
        };
        kova_llvm_bridge_cgu *cgu = NULL;
        STATUS(kova_llvm_bridge_cgu_create(&options, &cgu, &error),
               KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET);
        CHECK(cgu == NULL);
    }

    for (i = 0; i < sizeof(layout_triples) / sizeof(layout_triples[0]); ++i) {
        char canonical[256], offsets[128];
        uint64_t size, align;
        CHECK(kova_llvm_bridge_canonical_layout_target(
                  layout_triples[i], canonical, sizeof(canonical)) == KOVA_LLVM_BRIDGE_OK);
        CHECK(strstr(canonical, " 8 little") != NULL);
        STATUS(kova_llvm_bridge_layout_query(
                   layout_triples[i], "%Pair = type { i8, [15 x i8], i64 }", "%Pair",
                   &size, &align, offsets, sizeof(offsets), &error), KOVA_LLVM_BRIDGE_OK);
        CHECK(size == 24 && align == 8 && strcmp(offsets, "[0,1,16]") == 0);
    }
}

#ifndef _WIN32
static void test_worker_self_exec(const char *directory)
{
    const kova_llvm_bridge_cgu_options options = {
        {KOVA_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"}, 0, 1, NULL
    };
    char object[4096], output[4096];
    const char *args[] = {"--export=main", object};
    const kova_llvm_bridge_link_options link = {
        options.target, KOVA_LLVM_BRIDGE_WASM_STANDALONE, output, args, 2
    };
    kova_llvm_bridge_cgu *cgu;

    make_path(object, sizeof(object), directory, "worker self-exec.o");
    make_path(output, sizeof(output), directory, "worker self-exec.wasm");
    /* A01c + G01: emit_object executes directly in-process (zero module.bc spawn). */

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
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, object, NULL, &error), KOVA_LLVM_BRIDGE_OK);
    kova_llvm_bridge_cgu_destroy(cgu);
    STATUS(kova_llvm_bridge_link_wasm(&link, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(file_contains(output, "\0asm", 4) && file_contains(output, "main", 4));
    CHECK(remove(object) == 0 && remove(output) == 0);
}
#endif

/* ---------------------------------------------------------------------------
 * M18-B: Direct CBPIR v1 -> llvm::IRBuilder lowering C ABI unit tests
 * --------------------------------------------------------------------------- */
typedef struct {
    uint32_t magic;
    uint16_t version;
    uint16_t header_size;
    uint64_t total_size;
    uint64_t dir_offset;
    uint32_t section_count;
    uint32_t module_flags;
    uint32_t pkg_name_sym;
    uint32_t entry_fn_id;
    uint8_t  blake3[24];
} test_cbpir_header;

typedef struct {
    uint32_t kind;
    uint32_t stride;
    uint64_t offset;
    uint64_t count;
} test_cbpir_dir;

typedef struct {
    uint32_t str_off;
    uint32_t str_len;
    uint64_t hash;
} test_cbpir_sym;

typedef struct {
    uint8_t  kind;
    uint8_t  flags;
    uint16_t tag_bits;
    uint32_t align;
    uint32_t name_sym;
    uint32_t pkg_fp_sym;
    uint32_t first;
    uint32_t second;
    uint32_t extra_start;
    uint32_t extra_len;
} test_cbpir_type;

typedef struct {
    uint32_t name_sym;
    uint32_t type_id;
    uint32_t align;
    uint32_t flags;
} test_cbpir_field;

typedef struct {
    uint32_t name_sym;
    uint32_t params_start;
    uint32_t params_len;
    uint32_t tag;
} test_cbpir_variant;

typedef struct {
    uint8_t  kind;
    uint8_t  flags;
    uint16_t pad;
    uint32_t name_sym;
    uint32_t target_sym;
    uint32_t type_id;
    uint32_t extra_start;
    uint32_t extra_len;
    uint64_t context_id;
} test_cbpir_global;

typedef struct {
    uint32_t name_sym;
    uint32_t link_sym;
    uint32_t export_sym;
    uint32_t ret_type;
    uint32_t params_start;
    uint32_t params_len;
    uint32_t decl_span;
    uint32_t tls_dtor_fn;
    uint32_t flags;
    uint32_t pod_index;
    uint64_t effect_mask;
} test_cbpir_func;

typedef struct {
    uint32_t fn_id;
    uint32_t blocks_start;
    uint32_t blocks_len;
    uint32_t insts_start;
    uint32_t insts_len;
    uint32_t spans_start;
    uint32_t spans_len;
    uint32_t scopes_start;
    uint32_t scopes_len;
    uint32_t decl_span_id;
    uint32_t entry_block;
    uint32_t reserved;
} test_cbpir_pod;

typedef struct {
    uint32_t insts_start;
    uint32_t insts_len;
    uint32_t tail_inst;
    uint32_t cleanups_start;
    uint32_t cleanups_len;
    uint32_t flags;
} test_cbpir_block;

typedef struct {
    uint16_t opcode;
    uint16_t flags;
    uint32_t result_id;
    uint32_t type_id;
    uint32_t op0;
    uint32_t op1;
    uint32_t op2;
    uint32_t span_id;
    uint32_t scope_id;
} test_cbpir_inst;

typedef struct {
    uint64_t bits_or_off;
    uint32_t len_or_hi;
    uint32_t type_id;
} test_cbpir_const;

typedef struct {
    uint32_t line;
    uint16_t col;
    uint16_t file_id;
} test_cbpir_span;

typedef struct {
    uint32_t path_sym;
    uint32_t flags;
} test_cbpir_file;

static void test_pir_wire_sizes(void)
{
    CHECK(sizeof(test_cbpir_header) == 64);
    CHECK(sizeof(test_cbpir_dir) == 24);
    CHECK(sizeof(test_cbpir_sym) == 16);
    CHECK(sizeof(test_cbpir_type) == 32);
    CHECK(sizeof(test_cbpir_field) == 16);
    CHECK(sizeof(test_cbpir_variant) == 16);
    CHECK(sizeof(test_cbpir_global) == 32);
    CHECK(sizeof(test_cbpir_func) == 48);
    CHECK(sizeof(test_cbpir_pod) == 48);
    CHECK(sizeof(test_cbpir_block) == 24);
    CHECK(sizeof(test_cbpir_inst) == 32);
    CHECK(sizeof(test_cbpir_const) == 16);
    CHECK(sizeof(test_cbpir_span) == 8);
    CHECK(sizeof(test_cbpir_file) == 8);
}

#define TB_NONE 0xFFFFFFFFu
#define TB_CAP 256

typedef struct {
    char strtab[4096];
    uint32_t strtab_len;
    test_cbpir_sym syms[TB_CAP];
    uint32_t sym_count;
    test_cbpir_type types[TB_CAP];
    uint32_t type_count;
    test_cbpir_field fields[TB_CAP];
    uint32_t field_count;
    test_cbpir_variant variants[TB_CAP];
    uint32_t variant_count;
    test_cbpir_global globals[TB_CAP];
    uint32_t global_count;
    test_cbpir_func funcs[TB_CAP];
    uint32_t func_count;
    test_cbpir_pod pods[TB_CAP];
    uint32_t pod_count;
    test_cbpir_block blocks[TB_CAP];
    uint32_t block_count;
    test_cbpir_inst insts[TB_CAP];
    uint32_t inst_count;
    uint32_t extra_u32[1024];
    uint32_t extra_count;
    test_cbpir_const consts[TB_CAP];
    uint32_t const_count;
    test_cbpir_span spans[TB_CAP];
    uint32_t span_count;
    test_cbpir_file files[TB_CAP];
    uint32_t file_count;
} cbpir_builder;

static void cb_init(cbpir_builder *b) { memset(b, 0, sizeof(*b)); }

static uint32_t cb_sym(cbpir_builder *b, const char *s)
{
    uint32_t len = (uint32_t)strlen(s);
    uint32_t off = b->strtab_len;
    CHECK(off + len + 1 < sizeof(b->strtab));
    memcpy(b->strtab + off, s, len + 1);
    b->strtab_len += len + 1;
    CHECK(b->sym_count < TB_CAP);
    uint32_t id = b->sym_count++;
    b->syms[id].str_off = off;
    b->syms[id].str_len = len;
    b->syms[id].hash = 0;
    return id;
}

static uint32_t cb_type(cbpir_builder *b, uint8_t kind, uint8_t flags, uint16_t tag_bits,
                        uint32_t align, uint32_t name_sym, uint32_t first, uint32_t second,
                        uint32_t extra_start, uint32_t extra_len)
{
    CHECK(b->type_count < TB_CAP);
    uint32_t id = b->type_count++;
    b->types[id].kind = kind;
    b->types[id].flags = flags;
    b->types[id].tag_bits = tag_bits;
    b->types[id].align = align;
    b->types[id].name_sym = name_sym;
    b->types[id].pkg_fp_sym = TB_NONE;
    b->types[id].first = first;
    b->types[id].second = second;
    b->types[id].extra_start = extra_start;
    b->types[id].extra_len = extra_len;
    return id;
}

static uint32_t cb_field(cbpir_builder *b, uint32_t name_sym, uint32_t type_id, uint32_t align, uint32_t flags)
{
    CHECK(b->field_count < TB_CAP);
    uint32_t id = b->field_count++;
    b->fields[id].name_sym = name_sym;
    b->fields[id].type_id = type_id;
    b->fields[id].align = align;
    b->fields[id].flags = flags;
    return id;
}

static uint32_t cb_extra(cbpir_builder *b, uint32_t w)
{
    CHECK(b->extra_count < 1024);
    uint32_t id = b->extra_count++;
    b->extra_u32[id] = w;
    return id;
}

static uint32_t cb_variant(cbpir_builder *b, uint32_t name_sym, uint32_t params_start,
                           uint32_t params_len, uint32_t tag)
{
    CHECK(b->variant_count < TB_CAP);
    uint32_t id = b->variant_count++;
    b->variants[id].name_sym = name_sym;
    b->variants[id].params_start = params_start;
    b->variants[id].params_len = params_len;
    b->variants[id].tag = tag;
    return id;
}

static uint32_t cb_const_str(cbpir_builder *b, const char *s, uint32_t type_id)
{
    uint32_t len = (uint32_t)strlen(s);
    uint32_t off = b->strtab_len;
    CHECK(off + len + 1 < sizeof(b->strtab));
    memcpy(b->strtab + off, s, len + 1);
    b->strtab_len += len + 1;
    CHECK(b->const_count < TB_CAP);
    uint32_t id = b->const_count++;
    b->consts[id].bits_or_off = off;
    b->consts[id].len_or_hi = len;
    b->consts[id].type_id = type_id;
    return id;
}

static uint32_t cb_const_int(cbpir_builder *b, uint64_t val, uint32_t type_id)
{
    CHECK(b->const_count < TB_CAP);
    uint32_t id = b->const_count++;
    b->consts[id].bits_or_off = val;
    b->consts[id].len_or_hi = 0; /* CBPIR_CONST_INT */
    b->consts[id].type_id = type_id;
    return id;
}

static uint32_t cb_inst(cbpir_builder *b, uint16_t op, uint16_t flags, uint32_t res_id,
                        uint32_t type_id, uint32_t op0, uint32_t op1, uint32_t op2, uint32_t span_id)
{
    CHECK(b->inst_count < TB_CAP);
    uint32_t id = b->inst_count++;
    b->insts[id].opcode = op;
    b->insts[id].flags = flags;
    b->insts[id].result_id = res_id;
    b->insts[id].type_id = type_id;
    b->insts[id].op0 = op0;
    b->insts[id].op1 = op1;
    b->insts[id].op2 = op2;
    b->insts[id].span_id = span_id;
    b->insts[id].scope_id = TB_NONE;
    return id;
}

static uint32_t cb_block(cbpir_builder *b, uint32_t insts_start, uint32_t insts_len, uint32_t flags)
{
    CHECK(b->block_count < TB_CAP);
    uint32_t id = b->block_count++;
    b->blocks[id].insts_start = insts_start;
    b->blocks[id].insts_len = insts_len;
    b->blocks[id].tail_inst = TB_NONE;
    b->blocks[id].cleanups_start = 0;
    b->blocks[id].cleanups_len = 0;
    b->blocks[id].flags = flags;
    return id;
}

static uint32_t cb_func(cbpir_builder *b, const char *name, const char *link, uint32_t ret_ty,
                        uint32_t pstart, uint32_t plen, uint32_t flags, uint32_t dtor_fn)
{
    CHECK(b->func_count < TB_CAP);
    uint32_t id = b->func_count++;
    b->funcs[id].name_sym = cb_sym(b, name);
    b->funcs[id].link_sym = cb_sym(b, link);
    b->funcs[id].export_sym = TB_NONE;
    b->funcs[id].ret_type = ret_ty;
    b->funcs[id].params_start = pstart;
    b->funcs[id].params_len = plen;
    b->funcs[id].decl_span = TB_NONE;
    b->funcs[id].tls_dtor_fn = dtor_fn;
    b->funcs[id].flags = flags;
    b->funcs[id].pod_index = TB_NONE;
    b->funcs[id].effect_mask = 0;
    return id;
}

typedef struct {
    uint64_t size;
    uint32_t align, layout_flags, p0, p1;
} tb_ty_layout;

typedef struct {
    uint32_t decl_index, byte_offset, size, flags;
} tb_fld_layout;

static uint64_t tb_align_up(uint64_t v, uint64_t a) {
    return a <= 1 ? v : ((v + a - 1) / a) * a;
}

static int tb_pow2(uint32_t a) {
    return a >= 1 && a <= 4096 && (a & (a - 1)) == 0;
}

static const char *tb_sym(const cbpir_builder *b, uint32_t sid) {
    if (sid >= b->sym_count) return "";
    return b->strtab + b->syms[sid].str_off;
}

static int tb_is_sret(const cbpir_builder *b, uint32_t tid, int depth);
static int tb_compute_layout(const cbpir_builder *b, uint64_t ptr_b, uint32_t tid, int depth,
                             uint8_t *done, tb_ty_layout *out,
                             tb_fld_layout **fls, uint32_t *fl_n, uint32_t *fl_cap) {
    if (depth > 96) return 0;
    if (tid == TB_NONE) return 1;
    if (tid >= b->type_count) return 0;
    if (done[tid] == 2) return 1;
    if (done[tid] == 1) return 0;
    done[tid] = 1;
    const test_cbpir_type *t = &b->types[tid];
    tb_ty_layout tl = {0, 1, 0, 0, 0};
    switch (t->kind) {
    case 1: tl.size = 0; tl.align = 1; break;
    case 2: case 3: case 8: tl.size = 1; tl.align = 1; break;
    case 4: case 9: tl.size = 2; tl.align = 2; break;
    case 5: case 10: case 15: case 17: tl.size = 4; tl.align = 4; break;
    case 6: case 11: case 16: tl.size = 8; tl.align = 8; break;
    case 7: case 12: tl.size = 16; tl.align = 16; break;
    case 13: case 14: case 20: case 21: case 22: case 31: case 32: case 33: case 34: case 37:
        tl.size = ptr_b; tl.align = (uint32_t)ptr_b; break;
    case 18: case 19: tl.size = 24; tl.align = 8; break;
    case 29: case 30: case 35: case 36:
        tl.size = ptr_b * 2; tl.align = (uint32_t)ptr_b; break;
    case 28: { /* ARRAY */
        uint64_t esz = 1; uint32_t eal = 1;
        if (t->first != TB_NONE && (t->first >= b->type_count || b->types[t->first].kind != 1)) {
            if (!tb_compute_layout(b, ptr_b, t->first, depth + 1, done, out, fls, fl_n, fl_cap)) return 0;
            esz = out[t->first].size; eal = out[t->first].align;
        }
        uint64_t cnt = 0;
        if (t->second != TB_NONE) {
            if (t->second >= b->const_count) return 0;
            cnt = b->consts[t->second].bits_or_off;
        }
        tl.size = esz * cnt; tl.align = eal;
        break;
    }
    case 25: { /* OPT */
        int niche = (t->tag_bits >= 1 && t->tag_bits <= 5);
        int nullable = (t->first < b->type_count && (b->types[t->first].kind == 33 || b->types[t->first].kind == 36));
        if (niche || nullable) {
            if (t->first >= b->type_count) return 0;
            const test_cbpir_type *it = &b->types[t->first];
            if (niche && it->kind == 2) {
                tl.size = 1; tl.align = 1;
            } else if (niche && it->kind == 24) {
                uint64_t tsz = it->tag_bits == 8 ? 1 : it->tag_bits == 16 ? 2 : it->tag_bits == 64 ? 8 : 4;
                tl.size = tsz; tl.align = (uint32_t)tsz;
            } else {
                if (!tb_compute_layout(b, ptr_b, t->first, depth + 1, done, out, fls, fl_n, fl_cap)) return 0;
                tl.size = out[t->first].size; tl.align = out[t->first].align;
            }
            tl.layout_flags |= niche ? (1u << 4) : (1u << 5);
        } else {
            uint64_t psz = 1; uint32_t pal = 1;
            if (t->first != TB_NONE && (t->first >= b->type_count || b->types[t->first].kind != 1)) {
                if (!tb_compute_layout(b, ptr_b, t->first, depth + 1, done, out, fls, fl_n, fl_cap)) return 0;
                psz = out[t->first].size; pal = out[t->first].align;
            }
            uint64_t poff = tb_align_up(1, pal);
            tl.align = pal > 1 ? pal : 1;
            tl.size = tb_align_up(poff + psz, tl.align);
            tl.p0 = (uint32_t)poff;
        }
        break;
    }
    case 26: { /* RES */
        uint64_t ok_sz = 1, er_sz = 1; uint32_t ok_al = 1, er_al = 1;
        if (t->first != TB_NONE && (t->first >= b->type_count || b->types[t->first].kind != 1)) {
            if (!tb_compute_layout(b, ptr_b, t->first, depth + 1, done, out, fls, fl_n, fl_cap)) return 0;
            ok_sz = out[t->first].size; ok_al = out[t->first].align;
        }
        if (t->second != TB_NONE && (t->second >= b->type_count || b->types[t->second].kind != 1)) {
            if (!tb_compute_layout(b, ptr_b, t->second, depth + 1, done, out, fls, fl_n, fl_cap)) return 0;
            er_sz = out[t->second].size; er_al = out[t->second].align;
        }
        uint64_t ok_off = tb_align_up(1, ok_al);
        uint64_t er_off = tb_align_up(ok_off + ok_sz, er_al);
        tl.align = ok_al > er_al ? ok_al : er_al;
        tl.size = tb_align_up(er_off + er_sz, tl.align);
        tl.p0 = (uint32_t)ok_off; tl.p1 = (uint32_t)er_off;
        break;
    }
    case 27: { /* ERRUNION */
        uint64_t cap = 40;
        if ((size_t)t->extra_start + t->extra_len > b->extra_count) return 0;
        for (uint32_t i = 0; i < t->extra_len; ++i) {
            uint32_t mt = b->extra_u32[t->extra_start + i];
            if (!tb_compute_layout(b, ptr_b, mt, depth + 1, done, out, fls, fl_n, fl_cap)) return 0;
            if (out[mt].size > cap) cap = out[mt].size;
        }
        tl.align = 4; tl.size = tb_align_up(4 + cap, 4); tl.p0 = (uint32_t)cap;
        break;
    }
    case 24: { /* ENUM */
        if ((size_t)t->extra_start + t->extra_len > b->variant_count) return 0;
        if (t->align > 1 && !tb_pow2(t->align)) return 0;
        uint64_t cap = (t->tag_bits == 0) ? 32 : 0;
        for (uint32_t vi = 0; vi < t->extra_len; ++vi) {
            const test_cbpir_variant *v = &b->variants[t->extra_start + vi];
            if ((size_t)v->params_start + v->params_len > b->field_count) return 0;
            uint64_t vsz = 0;
            for (uint32_t pi = 0; pi < v->params_len; ++pi) {
                uint32_t pt = b->fields[v->params_start + pi].type_id;
                if (!tb_compute_layout(b, ptr_b, pt, depth + 1, done, out, fls, fl_n, fl_cap)) return 0;
                uint64_t item = out[pt].size > 8 ? out[pt].size : 8;
                vsz += tb_align_up(item, 8);
            }
            if (vsz > cap) cap = vsz;
        }
        uint64_t tsz = t->tag_bits == 8 ? 1 : t->tag_bits == 16 ? 2 : t->tag_bits == 64 ? 8 : 4;
        tl.align = t->align > tsz ? t->align : (uint32_t)tsz;
        tl.size = tb_align_up(tsz + cap, tl.align); tl.p0 = (uint32_t)cap;
        break;
    }
    case 23: { /* STRUCT */
        if ((size_t)t->extra_start + t->extra_len > b->field_count) return 0;
        int transparent = (t->flags & 4u) != 0u;
        int packed = !transparent && (t->flags & 1u) != 0u;
        if (!transparent && t->align > 0 && !tb_pow2(t->align)) return 0;
        if (transparent) tl.layout_flags |= (1u << 3);
        if (packed) tl.layout_flags |= (1u << 2);
        uint32_t type_al = (!transparent && t->align > 0) ? t->align : 1u;
        const char *tname = tb_sym(b, t->name_sym);
        int is_trap = strcmp(tname, "$isolate.native_trap") == 0;
        int reorder = !(t->flags & (1u | 2u | 4u | 64u)) && t->extra_len > 1 && strncmp(tname, "$tuple_", 7) != 0;
        typedef struct { uint32_t di, req, eff; uint64_t sz; int zst, msg; } ord_t;
        ord_t *ord = t->extra_len ? calloc(t->extra_len, sizeof(ord_t)) : NULL;
        int custom = (packed && type_al > 1);
        for (uint32_t fi = 0; fi < t->extra_len; ++fi) {
            const test_cbpir_field *f = &b->fields[t->extra_start + fi];
            if (!transparent && f->align && !tb_pow2(f->align)) { free(ord); return 0; }
            int is_msg = is_trap && strcmp(tb_sym(b, f->name_sym), "message") == 0 &&
                         f->type_id < b->type_count && (b->types[f->type_id].kind == 18 || b->types[f->type_id].kind == 19);
            uint64_t fsz; uint32_t fal;
            if (is_msg) { fsz = ptr_b; fal = (uint32_t)ptr_b; }
            else if (f->type_id == TB_NONE || (f->type_id < b->type_count && b->types[f->type_id].kind == 1)) {
                fsz = transparent ? 0 : 1; fal = 1;
            } else {
                if (!tb_compute_layout(b, ptr_b, f->type_id, depth + 1, done, out, fls, fl_n, fl_cap)) { free(ord); return 0; }
                fsz = out[f->type_id].size; fal = out[f->type_id].align;
            }
            uint32_t req = (!transparent && f->align) ? f->align : 1u;
            if (req > 1) custom = 1;
            uint32_t nat = (transparent && fsz == 0) ? 1u : (packed ? 1u : fal);
            uint32_t eff = req > nat ? req : nat;
            ord_t e = {fi, req, eff, fsz, transparent && fsz == 0, is_msg};
            uint32_t j = fi;
            while (reorder && j > 0 && ord[j - 1].eff < eff) { ord[j] = ord[j - 1]; --j; }
            ord[j] = e;
        }
        if (custom) tl.layout_flags |= 1u;
        uint32_t start = *fl_n;
        uint64_t cur = 0; uint32_t max_al = type_al; int reord = 0;
        for (uint32_t oi = 0; oi < t->extra_len; ++oi) {
            ord_t e = ord[oi];
            if (e.di != oi) reord = 1;
            uint32_t flf = (e.eff << 16) | (e.req > 1 ? 4u : 0u) | (e.msg ? 2u : 0u);
            uint64_t foff = 0;
            if (e.zst) flf |= 1u;
            else {
                foff = tb_align_up(cur, e.eff);
                cur = foff + e.sz;
                if (e.eff > max_al) max_al = e.eff;
            }
            if (*fl_n >= *fl_cap) { *fl_cap = *fl_cap ? *fl_cap * 2 : 16; *fls = realloc(*fls, *fl_cap * sizeof(tb_fld_layout)); }
            (*fls)[(*fl_n)++] = (tb_fld_layout){e.di, (uint32_t)foff, (uint32_t)e.sz, flf};
        }
        free(ord);
        if (reord) tl.layout_flags |= 2u;
        tl.align = max_al; tl.size = tb_align_up(cur, max_al); tl.p0 = start; tl.p1 = t->extra_len;
        break;
    }
    default: return 0;
    }
    if (tb_is_sret(b, tid, depth)) tl.layout_flags |= (1u << 6);
    out[tid] = tl;
    done[tid] = 2;
    return 1;
}

static int tb_is_sret(const cbpir_builder *b, uint32_t tid, int depth) {
    if (depth > 64 || tid >= b->type_count) return 0;
    const test_cbpir_type *t = &b->types[tid];
    if (t->kind == 23 && (t->flags & 4u)) {
        for (uint32_t i = 0; i < t->extra_len && t->extra_start + i < b->field_count; ++i) {
            uint32_t ft = b->fields[t->extra_start + i].type_id;
            if (ft < b->type_count && b->types[ft].kind != 1 &&
                !(b->types[ft].kind == 23 && b->types[ft].extra_len == 0))
                return tb_is_sret(b, ft, depth + 1);
        }
        return 0;
    }
    if (t->kind == 23 || t->kind == 24 || t->kind == 26 || t->kind == 28) return 1;
    if (t->kind == 25) {
        if (t->first < b->type_count && (b->types[t->first].kind == 33 || b->types[t->first].kind == 36)) return 0;
        if (t->tag_bits >= 1 && t->tag_bits <= 5)
            return t->first < b->type_count && b->types[t->first].kind == 23;
        return 1;
    }
    return 0;
}

static uint32_t *tb_build_layout_trailer(const cbpir_builder *b, uint32_t *out_words) {
    *out_words = 0;
    uint32_t tc = b->type_count;
    if (tc == 0) return NULL;
    uint8_t *done64 = calloc(tc, 1), *done32 = calloc(tc, 1);
    tb_ty_layout *l64 = calloc(tc, sizeof(tb_ty_layout)), *l32 = calloc(tc, sizeof(tb_ty_layout));
    tb_fld_layout *f64 = NULL, *f32 = NULL;
    uint32_t nf64 = 0, cf64 = 0, nf32 = 0, cf32 = 0;
    int ok = 1;
    for (uint32_t i = 0; i < tc && ok; ++i) ok = tb_compute_layout(b, 8, i, 0, done64, l64, &f64, &nf64, &cf64);
    for (uint32_t i = 0; i < tc && ok; ++i) ok = tb_compute_layout(b, 4, i, 0, done32, l32, &f32, &nf32, &cf32);
    free(done64); free(done32);
    if (!ok) { free(l64); free(l32); free(f64); free(f32); return NULL; }
    uint32_t w64 = tc * 6 + nf64 * 4, w32 = tc * 6 + nf32 * 4, total = w64 + w32 + 8;
    uint32_t *tw = calloc(total, sizeof(uint32_t));
    uint32_t s64 = b->extra_count, s32 = b->extra_count + w64, pos = 0;
    for (uint32_t i = 0; i < tc; ++i) { memcpy(tw + pos, &l64[i], 24); pos += 6; }
    for (uint32_t i = 0; i < nf64; ++i) { memcpy(tw + pos, &f64[i], 16); pos += 4; }
    for (uint32_t i = 0; i < tc; ++i) { memcpy(tw + pos, &l32[i], 24); pos += 6; }
    for (uint32_t i = 0; i < nf32; ++i) { memcpy(tw + pos, &f32[i], 16); pos += 4; }
    tw[pos++] = 0x54594c43u; tw[pos++] = 1u; tw[pos++] = tc;
    tw[pos++] = nf64; tw[pos++] = nf32; tw[pos++] = s64; tw[pos++] = s32; tw[pos++] = 0x54594c43u;
    free(l64); free(l32); free(f64); free(f32);
    *out_words = total;
    return tw;
}

static uint8_t *cb_serialize(const cbpir_builder *b, uint32_t mod_flags, uint32_t pkg_sym,
                             uint32_t entry_fn_id, size_t *out_size)
{
    uint32_t trailer_words = 0;
    uint32_t *trailer = tb_build_layout_trailer(b, &trailer_words);
    mod_flags &= ~(1u << 5);
    if (trailer_words > 0) mod_flags |= (1u << 5);
    const void *ptrs[14] = {
        b->strtab, b->syms, b->types, b->fields, b->variants, b->globals,
        b->funcs, b->pods, b->blocks, b->insts, b->extra_u32, b->consts,
        b->spans, b->files
    };
    const uint32_t strides[14] = {1, 16, 32, 16, 16, 32, 48, 48, 24, 32, 4, 16, 8, 8};
    const uint64_t counts[14] = {
        b->strtab_len, b->sym_count, b->type_count, b->field_count, b->variant_count,
        b->global_count, b->func_count, b->pod_count, b->block_count, b->inst_count,
        b->extra_count + trailer_words, b->const_count, b->span_count, b->file_count
    };
    uint64_t off = 64 + 14 * 24;
    test_cbpir_dir dirs[14];
    for (uint32_t i = 0; i < 14; ++i) {
        dirs[i].kind = i + 1;
        dirs[i].stride = strides[i];
        dirs[i].offset = off;
        dirs[i].count = counts[i];
        off = (off + counts[i] * strides[i] + 7u) & ~(uint64_t)7u;
    }
    uint8_t *buf = calloc(1, (size_t)off);
    CHECK(buf != NULL);
    test_cbpir_header hdr;
    memset(&hdr, 0, sizeof(hdr));
    hdr.magic = 0x52504243u;
    hdr.version = 1;
    hdr.header_size = 64;
    hdr.total_size = off;
    hdr.dir_offset = 64;
    hdr.section_count = 14;
    hdr.module_flags = mod_flags;
    hdr.pkg_name_sym = pkg_sym;
    hdr.entry_fn_id = entry_fn_id;
    memcpy(buf, &hdr, sizeof(hdr));
    memcpy(buf + 64, dirs, sizeof(dirs));
    for (uint32_t i = 0; i < 14; ++i) {
        if (i == 10) {
            if (b->extra_count > 0) memcpy(buf + dirs[10].offset, b->extra_u32, (size_t)b->extra_count * 4);
            if (trailer_words > 0) memcpy(buf + dirs[10].offset + (size_t)b->extra_count * 4, trailer, (size_t)trailer_words * 4);
        } else if (counts[i] > 0) {
            memcpy(buf + dirs[i].offset, ptrs[i], (size_t)(counts[i] * strides[i]));
        }
    }
    free(trailer);
    *out_size = (size_t)off;
    return buf;
}

typedef struct test_cgu_an_owner {
    CguAnalysisV1 an;
    uint32_t *flags, *symbol_fn, *sl_parent, *edge_offsets, *edge_targets;
    uint8_t *edge_kinds;
    CAbiPlanV1 cabi;
    CAbiSigV1 *sigs;
    CAbiArgV1 *args;
    CAbiPieceV1 *pieces;
} test_cgu_an_owner;

static void test_an_free(test_cgu_an_owner *o)
{
    free(o->flags); free(o->symbol_fn); free(o->sl_parent);
    free(o->edge_offsets); free(o->edge_targets); free(o->edge_kinds);
    free(o->sigs); free(o->args); free(o->pieces);
    memset(o, 0, sizeof(*o));
}

static test_cgu_an_owner test_an_build(const uint8_t *blob, size_t sz)
{
    test_cgu_an_owner o;
    memset(&o, 0, sizeof(o));
    if (!blob || sz < 64 + 14 * 24) return o;
    test_cbpir_dir dirs[14];
    memcpy(dirs, blob + 64, sizeof(dirs));
    uint32_t sc = (uint32_t)dirs[1].count;
    uint32_t fc = (uint32_t)dirs[6].count;
    o.flags = calloc(fc ? fc : 1, sizeof(uint32_t));
    o.symbol_fn = calloc(sc ? sc : 1, sizeof(uint32_t));
    o.sl_parent = calloc(fc ? fc : 1, sizeof(uint32_t));
    o.edge_offsets = calloc((size_t)fc + 1, sizeof(uint32_t));
    for (uint32_t i = 0; i < sc; ++i) o.symbol_fn[i] = TB_NONE;
    for (uint32_t i = 0; i < fc; ++i) o.sl_parent[i] = TB_NONE;
    const test_cbpir_type *types = (const test_cbpir_type *)(blob + dirs[2].offset);
    const test_cbpir_field *fields = (const test_cbpir_field *)(blob + dirs[3].offset);
    const test_cbpir_func *funcs = (const test_cbpir_func *)(blob + dirs[6].offset);
    const test_cbpir_pod *pods = (const test_cbpir_pod *)(blob + dirs[7].offset);
    const test_cbpir_inst *insts = (const test_cbpir_inst *)(blob + dirs[9].offset);
    uint32_t pc = (uint32_t)dirs[7].count, ic = (uint32_t)dirs[9].count;
    uint32_t cap_e = 16, ne = 0;
    o.edge_targets = calloc(cap_e, sizeof(uint32_t));
    o.edge_kinds = calloc(cap_e, sizeof(uint8_t));
    for (uint32_t fi = 0; fi < fc; ++fi) {
        o.edge_offsets[fi] = ne;
        const test_cbpir_func *fd = &funcs[fi];
        if (fd->pod_index == TB_NONE || fd->pod_index >= pc) continue;
        const test_cbpir_pod *pod = &pods[fd->pod_index];
        for (uint32_t k = 0; k < pod->insts_len && pod->insts_start + k < ic; ++k) {
            const test_cbpir_inst *ins = &insts[pod->insts_start + k];
            if (ins->opcode == 1u || ins->opcode == 2u || ins->opcode == 18u || ins->opcode == 22u)
                o.flags[fi] |= (1u << 4);
            if ((ins->opcode == 37u || ins->opcode == 38u || ins->opcode == 39u) && ins->op2 < fc && !(ins->flags & 1u)) {
                while (ne >= cap_e) {
                    cap_e *= 2;
                    o.edge_targets = realloc(o.edge_targets, cap_e * sizeof(uint32_t));
                    o.edge_kinds = realloc(o.edge_kinds, cap_e * sizeof(uint8_t));
                }
                o.edge_targets[ne] = ins->op2; o.edge_kinds[ne] = 0; ++ne;
            }
        }
    }
    o.edge_offsets[fc] = ne;
    uint32_t cap_s = fc ? fc : 1, cap_a = 16, cap_p = 16;
    o.sigs = calloc(cap_s, sizeof(CAbiSigV1));
    o.args = calloc(cap_a, sizeof(CAbiArgV1));
    o.pieces = calloc(cap_p, sizeof(CAbiPieceV1));
    uint32_t ns = 0, na = 0, np = 0;
    for (uint32_t fi = 0; fi < fc; ++fi) {
        const test_cbpir_func *fd = &funcs[fi];
        int is_c = ((fd->flags & ((1u << 0) | (1u << 21))) == (1u << 0));
        int is_exp = (fd->export_sym != TB_NONE);
        if (!is_c && !is_exp) continue;
        while (na + 1 + fd->params_len > cap_a) { cap_a *= 2; o.args = realloc(o.args, cap_a * sizeof(CAbiArgV1)); }
        while (np + 1 + fd->params_len > cap_p) { cap_p *= 2; o.pieces = realloc(o.pieces, cap_p * sizeof(CAbiPieceV1)); }
        uint32_t astart = na;
        for (uint32_t pi = 0; pi <= fd->params_len; ++pi) {
            uint32_t tid = (pi == 0) ? fd->ret_type : fields[fd->params_start + pi - 1].type_id;
            CAbiArgV1 arg; memset(&arg, 0, sizeof(arg));
            arg.orig_type_id = tid; arg.layout_align = 1; arg.piece_start = np;
            if (tid != TB_NONE && tid < dirs[2].count && types[tid].kind != 1) {
                CAbiPieceV1 pc; memset(&pc, 0, sizeof(pc));
                pc.kind = 8; pc.count = 1; pc.width = (uint16_t)(types[tid].align ? types[tid].align : 8); pc.type_id = tid;
                o.pieces[np++] = pc;
                arg.layout_size = pc.width; arg.layout_align = pc.width; arg.piece_count = 1;
            }
            o.args[na++] = arg;
        }
        CAbiSigV1 sig; memset(&sig, 0, sizeof(sig));
        sig.key_id = fi; sig.arg_start = astart; sig.param_count = fd->params_len;
        o.sigs[ns++] = sig;
    }
    o.cabi.version = 1; o.cabi.family = 1; o.cabi.sig_count = ns; o.cabi.arg_count = na; o.cabi.piece_count = np;
    o.cabi.sigs = o.sigs; o.cabi.args = o.args; o.cabi.pieces = o.pieces;
    o.an.version = 1; o.an.fn_count = fc; o.an.edge_count = ne; o.an.sym_count = sc;
    o.an.blob_addr = (size_t)blob; o.an.blob_len = sz;
    o.an.flags = o.flags; o.an.symbol_fn = o.symbol_fn; o.an.sl_parent = o.sl_parent;
    o.an.edge_offsets = o.edge_offsets; o.an.edge_targets = o.edge_targets; o.an.edge_kinds = o.edge_kinds;
    return o;
}

static kova_llvm_bridge_status test_lower_pir(kova_llvm_bridge_cgu *cgu, const uint8_t *blob, size_t sz,
                                              const kova_llvm_bridge_pir_options *opts,
                                              kova_llvm_bridge_error *err)
{
    test_cgu_an_owner o = test_an_build(blob, sz);
    kova_llvm_bridge_status st = kova_llvm_bridge_cgu_set_c_abi_plan(cgu, &o.cabi, err);
    if (st == KOVA_LLVM_BRIDGE_OK)
        st = kova_llvm_bridge_cgu_lower_pir_analyzed(cgu, blob, sz, opts, &o.an, err);
    test_an_free(&o);
    return st;
}

static void pir_compile_and_verify(const char *directory, const char *tag,
                                   const uint8_t *blob, size_t blob_size,
                                   const kova_llvm_bridge_pir_options *pir_opts,
                                   uint32_t opt_level, uint32_t sanitizer,
                                   int run_coro_pass, const char *must_contain_ir)
{
    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_cgu *cgu = create(&cgu_opts);
    char ir_path[4096], obj_path[4096];
    char ir_name[128], obj_name[128];
    snprintf(ir_name, sizeof(ir_name), "pir_%s.ll", tag);
    snprintf(obj_name, sizeof(obj_name), "pir_%s.o", tag);
    make_path(ir_path, sizeof(ir_path), directory, ir_name);
    make_path(obj_path, sizeof(obj_path), directory, obj_name);

    STATUS(test_lower_pir(cgu, blob, blob_size, pir_opts, &error),
           KOVA_LLVM_BRIDGE_OK);
    if (must_contain_ir) {
        STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, ir_path, &error), KOVA_LLVM_BRIDGE_OK);
        CHECK(file_contains(ir_path, must_contain_ir, strlen(must_contain_ir)));
        CHECK(remove(ir_path) == 0);
    }
    if (run_coro_pass) {
        STATUS(kova_llvm_bridge_cgu_run_coroutine_passes(cgu, &error), KOVA_LLVM_BRIDGE_OK);
    }
    STATUS(kova_llvm_bridge_cgu_optimize_sanitized(cgu, opt_level, sanitizer, &error),
           KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, obj_path, NULL, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(remove(obj_path) == 0);
    kova_llvm_bridge_cgu_destroy(cgu);
}

static void test_pir_unit_aggregate(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "unit");
    uint32_t t_void = cb_type(&b, 1 /*VOID*/, 0, 0, 1, cb_sym(&b, "void"), TB_NONE, TB_NONE, 0, 0);
    CHECK(t_void == 0);
    uint32_t fn = cb_func(&b, "unit", "kova_fn_unit", t_void, 0, 0, 0, TB_NONE);
    cb_inst(&b, 15 /*AGGREGATE*/, 0, 0, t_void, 0, 0, 0, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, TB_NONE, 0, 0, TB_NONE);
    cb_extra(&b, 0);
    cb_extra(&b, 1);
    cb_block(&b, 0, 2, 1);
    b.funcs[fn].pod_index = 0;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn, 0, 1, 0, 2, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
    kova_llvm_bridge_pir_options opts = {0, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "unit.pir"};
    pir_compile_and_verify(directory, "unit", blob, sz, &opts, 0,
                           KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, "ret void");
    free(blob);
}

static void test_pir_unit_aggregate_void_call(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "unit_call");
    uint32_t t_void = cb_type(&b, 1 /*VOID*/, 0, 0, 1, cb_sym(&b, "void"), TB_NONE, TB_NONE, 0, 0);
    CHECK(t_void == 0);
    uint32_t effect = cb_func(&b, "effect", "unit_effect", t_void, 0, 0, 1 /*EXTERN*/, TB_NONE);
    uint32_t fn = cb_func(&b, "unit_call", "kova_fn_unit_call", t_void, 0, 0, 0, TB_NONE);

    /* JUMP selects raw SSA. The aggregate consumes the preceding call's result. */
    cb_inst(&b, 18 /*JUMP*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);
    cb_inst(&b, 13 /*CALL*/, 0, 1, t_void, 0, 0, effect, TB_NONE);
    uint32_t args = cb_extra(&b, 1);
    cb_inst(&b, 15 /*AGGREGATE*/, 0, 2, t_void, args, 1, 0, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, TB_NONE, 0, 0, TB_NONE);
    uint32_t entry = cb_extra(&b, 0);
    cb_block(&b, entry, 1, 1);
    uint32_t body = cb_extra(&b, 1);
    cb_extra(&b, 2);
    cb_extra(&b, 3);
    cb_block(&b, body, 3, 0);
    b.funcs[fn].pod_index = 0;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn, 0, 2, 0, 4, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
    kova_llvm_bridge_pir_options opts = {0, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "unit_call.pir"};
    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_cgu *cgu = create(&cgu_opts);
    char path[4096];
    make_path(path, sizeof(path), directory, "pir_unit_call.ll");
    STATUS(test_lower_pir(cgu, blob, sz, &opts, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, path, &error), KOVA_LLVM_BRIDGE_OK);
    FILE *ir = fopen(path, "r");
    CHECK(ir != NULL);
    char line[4096];
    unsigned calls = 0;
    while (fgets(line, sizeof(line), ir)) {
        if (strstr(line, "call void @unit_effect(")) ++calls;
    }
    CHECK(!ferror(ir));
    fclose(ir);
    CHECK(calls == 1);
    CHECK(remove(path) == 0);
    kova_llvm_bridge_cgu_destroy(cgu);
    free(blob);
}

/* Test 1: Arithmetic, loops, switches, and @main wrapper */
static void test_pir_arith_ctrl_main(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "arith_demo");
    uint32_t t_i64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_bool = cb_type(&b, 2 /*BOOL*/, 0, 0, 1, cb_sym(&b, "bool"), TB_NONE, TB_NONE, 0, 0);

    uint32_t p0 = cb_field(&b, cb_sym(&b, "n"), t_i64, 8, 0);
    uint32_t fn_sum = cb_func(&b, "sum_loop", "kova_fn_sum_loop", t_i64, p0, 1, 0, TB_NONE);
    uint32_t fn_main = cb_func(&b, "main", "kova_fn_main", t_i64, 0, 0, 0, TB_NONE);

    /* Pod 0: sum_loop(n) using raw SSA loop + PHI + SWITCH */
    uint32_t c0 = cb_const_int(&b, 0, t_i64);
    uint32_t c1 = cb_const_int(&b, 1, t_i64);
    uint32_t c10 = cb_const_int(&b, 10, t_i64);
    uint32_t p_insts = b.inst_count;
    uint32_t p_blks = b.block_count;
    /* inst 0: PARAM 0 (n) */
    cb_inst(&b, 2 /*PARAM*/, 0, 0, t_i64, 0, 0, 0, TB_NONE);
    /* inst 1: CONST 0 */
    cb_inst(&b, 3 /*CONST*/, 0, 1, t_i64, c0, 0, 0, TB_NONE);
    /* inst 2: CONST 1 */
    cb_inst(&b, 3 /*CONST*/, 0, 2, t_i64, c1, 0, 0, TB_NONE);
    /* inst 3: SWITCH n -> default bb1, case 0 -> bb3 */
    uint32_t sw_s = cb_extra(&b, 1); /* default bb1 */
    cb_extra(&b, c0); cb_extra(&b, 3);
    cb_inst(&b, 14 /*SWITCH*/, 0, TB_NONE, TB_NONE, sw_s, 3, 0, TB_NONE);
    /* inst 4: PHI acc = [bb0: 0, bb2: acc_next] */
    uint32_t phi_s = cb_extra(&b, 0); cb_extra(&b, 1);
    cb_extra(&b, 2); cb_extra(&b, 7);
    cb_inst(&b, 22 /*PHI*/, 0, 4, t_i64, phi_s, 4, 0, TB_NONE);
    /* inst 5: PHI i = [bb0: 0, bb2: i_next] */
    uint32_t phi2_s = cb_extra(&b, 0); cb_extra(&b, 1);
    cb_extra(&b, 2); cb_extra(&b, 8);
    cb_inst(&b, 22 /*PHI*/, 0, 5, t_i64, phi2_s, 4, 0, TB_NONE);
    /* inst 6: LT i < n */
    cb_inst(&b, 12 /*LT*/, 0, 6, t_bool, 5, 0, 0, TB_NONE);
    /* inst 7: ADD acc + i */
    cb_inst(&b, 7 /*ADD*/, 0, 7, t_i64, 4, 5, 0, TB_NONE);
    /* inst 8: ADD i + 1 */
    cb_inst(&b, 7 /*ADD*/, 0, 8, t_i64, 5, 2, 0, TB_NONE);
    /* inst 9: BRANCH cond -> bb2 else bb3 */
    cb_inst(&b, 19 /*BRANCH*/, 0, TB_NONE, TB_NONE, 6, 2, 3, TB_NONE);
    /* inst 10: JUMP bb1 */
    cb_inst(&b, 18 /*JUMP*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);
    /* inst 11: RETURN acc */
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 4, 0, 0, TB_NONE);
    /* inst 12: RETURN 0 */
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);

    uint32_t b0s = cb_extra(&b, 0); cb_extra(&b, 1); cb_extra(&b, 2); cb_extra(&b, 3);
    cb_block(&b, b0s, 4, 1);
    uint32_t b1s = cb_extra(&b, 4); cb_extra(&b, 5); cb_extra(&b, 6); cb_extra(&b, 9);
    cb_block(&b, b1s, 4, 4);
    uint32_t b2s = cb_extra(&b, 7); cb_extra(&b, 8); cb_extra(&b, 10);
    cb_block(&b, b2s, 3, 0);
    uint32_t b3s = cb_extra(&b, 12);
    cb_block(&b, b3s, 1, 0);

    b.funcs[fn_sum].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){
        fn_sum, p_blks, 4, p_insts, 13, 0, 0, 0, 0, TB_NONE, 0, 0
    };

    /* Pod 1: main() -> sum_loop(10) */
    uint32_t m_insts = b.inst_count;
    uint32_t m_blks = b.block_count;
    cb_inst(&b, 3 /*CONST*/, 0, 0, t_i64, c10, 0, 0, TB_NONE);
    uint32_t call_s = cb_extra(&b, 0);
    cb_inst(&b, 13 /*CALL*/, 0, 1, t_i64, call_s, 1, fn_sum, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);
    uint32_t mb0 = cb_extra(&b, 0); cb_extra(&b, 1); cb_extra(&b, 2);
    cb_block(&b, mb0, 3, 1);
    b.funcs[fn_main].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){
        fn_main, m_blks, 1, m_insts, 3, 0, 0, 0, 0, TB_NONE, 0, 0
    };

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, fn_main, &sz);
    kova_llvm_bridge_pir_options opts = {
        2, KOVA_LLVM_BRIDGE_PIR_FLAG_ENTRY, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "arith.pir"
    };
    pir_compile_and_verify(directory, "arith_main", blob, sz, &opts, 2,
                           KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, "keel_rt_domain_boot");
    free(blob);
}

/* Test 2: Structs (packed/align/dps_sret >16B), enums, closures ({ptr, ptr} + INVOKE) */
static void test_pir_structs_sret_closures(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "agg_demo");
    uint32_t t_i64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_u8 = cb_type(&b, 8 /*U8*/, 0, 0, 1, cb_sym(&b, "u8"), TB_NONE, TB_NONE, 0, 0);
    /* BigStruct (24 bytes > 16B -> triggers dps_sret at opt_level=2!) */
    uint32_t f_start = cb_field(&b, cb_sym(&b, "a"), t_i64, 8, 0);
    cb_field(&b, cb_sym(&b, "b"), t_i64, 8, 0);
    cb_field(&b, cb_sym(&b, "c"), t_i64, 8, 0);
    uint32_t t_big = cb_type(&b, 23 /*STRUCT*/, 2 /*STRUCT_C*/, 0, 8, cb_sym(&b, "BigStruct"),
                             TB_NONE, TB_NONE, f_start, 3);
    /* PackedStruct with custom alignment */
    uint32_t pf_start = cb_field(&b, cb_sym(&b, "tag"), t_u8, 1, 0);
    cb_field(&b, cb_sym(&b, "val"), t_i64, 16, 0);
    (void)cb_type(&b, 23 /*STRUCT*/, 1 /*PACKED*/, 0, 16, cb_sym(&b, "PackedAlign"),
                  TB_NONE, TB_NONE, pf_start, 2);
    /* Enum */
    uint32_t v_start = b.variant_count;
    b.variants[b.variant_count++] = (test_cbpir_variant){cb_sym(&b, "Empty"), 0, 0, 0};
    b.variants[b.variant_count++] = (test_cbpir_variant){cb_sym(&b, "Val"), f_start, 1, 1};
    (void)cb_type(&b, 24 /*ENUM*/, 0, 32, 4, cb_sym(&b, "MyEnum"), TB_NONE, TB_NONE, v_start, 2);
    /* Closure type (i64) -> i64 */
    uint32_t t_clos = cb_type(&b, 35 /*CLOSURE*/, 0, 0, 8, TB_NONE, t_i64, TB_NONE, 0, 0);

    uint32_t p_x = cb_field(&b, cb_sym(&b, "x"), t_i64, 8, 0);
    uint32_t fn_make = cb_func(&b, "make_big", "kova_fn_make_big", t_big, p_x, 1,
                               (1u << 19) /*CBPIR_FN_DPS_SRET*/, TB_NONE);
    uint32_t fn_inc = cb_func(&b, "inc", "kova_fn_inc", t_i64, p_x, 1, 0, TB_NONE);
    uint32_t fn_use = cb_func(&b, "use_all", "kova_fn_use_all", t_i64, p_x, 1, 0, TB_NONE);

    uint32_t c1 = cb_const_int(&b, 1, t_i64);
    /* Pod 0: make_big(x) -> BigStruct{x, x, x} */
    uint32_t i0 = b.inst_count, b0 = b.block_count;
    cb_inst(&b, 50 /*VAR*/, 0, 0, t_i64, b.fields[p_x].name_sym, 0, 0, TB_NONE);
    uint32_t agg_s = cb_extra(&b, 0); cb_extra(&b, 0); cb_extra(&b, 0);
    cb_inst(&b, 15 /*AGGREGATE*/, 0, 1, t_big, agg_s, 3, 0, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);
    uint32_t m0 = cb_extra(&b, 2);
    cb_block(&b, m0, 1, 1);
    b.funcs[fn_make].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_make, b0, 1, i0, 3, 0, 0, 0, 0, TB_NONE, 0, 0};

    /* Pod 1: inc(x) -> x + 1 */
    uint32_t i1 = b.inst_count, b1 = b.block_count;
    cb_inst(&b, 50 /*VAR*/, 0, 0, t_i64, b.fields[p_x].name_sym, 0, 0, TB_NONE);
    cb_inst(&b, 3 /*CONST*/, 0, 1, t_i64, c1, 0, 0, TB_NONE);
    cb_inst(&b, 7 /*ADD*/, 0, 2, t_i64, 0, 1, 0, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 2, 0, 0, TB_NONE);
    uint32_t m1 = cb_extra(&b, 3);
    cb_block(&b, m1, 1, 1);
    b.funcs[fn_inc].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_inc, b1, 1, i1, 4, 0, 0, 0, 0, TB_NONE, 0, 0};

    /* Pod 2: use_all(x) -> let cl = CLOSURE(inc); let big = make_big(INVOKE(cl, x)); ret big.a */
    uint32_t i2 = b.inst_count, b2 = b.block_count;
    cb_inst(&b, 91 /*CLOSURE*/, 0, 0, t_clos, fn_inc, TB_NONE, b.funcs[fn_inc].name_sym, TB_NONE);
    cb_inst(&b, 50 /*VAR*/, 0, 1, t_i64, b.fields[p_x].name_sym, 0, 0, TB_NONE);
    uint32_t inv_s = cb_extra(&b, 1);
    cb_inst(&b, 93 /*INVOKE*/, 0, 2, t_i64, inv_s, 1, 0, TB_NONE);
    uint32_t mk_s = cb_extra(&b, 2);
    cb_inst(&b, 13 /*CALL*/, 0, 3, t_big, mk_s, 1, fn_make, TB_NONE);
    cb_inst(&b, 71 /*FIELD*/, 0, 4, t_i64, 3, 0, b.fields[f_start].name_sym, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 4, 0, 0, TB_NONE);
    uint32_t m2 = cb_extra(&b, 5);
    cb_block(&b, m2, 1, 1);
    b.funcs[fn_use].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_use, b2, 1, i2, 6, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
    kova_llvm_bridge_pir_options opts = {
        2, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "agg.pir"
    };
    pir_compile_and_verify(directory, "structs_closures", blob, sz, &opts, 2,
                           KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, "sret(%struct.BigStruct)");
    free(blob);
}

static void test_pir_seed_tuple_order(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "seed_tuple");
    uint32_t i32 = cb_type(&b, 5 /*I32*/, 0, 0, 4, cb_sym(&b, "i32"), TB_NONE, TB_NONE, 0, 0);
    uint32_t str = cb_type(&b, 18 /*STRING*/, 0, 0, 8, cb_sym(&b, "String"), TB_NONE, TB_NONE, 0, 0);
    uint32_t start = cb_field(&b, cb_sym(&b, "0"), i32, 0, 0);
    cb_field(&b, cb_sym(&b, "1"), str, 0, 0);
    /* Stage-0 emits tuples without STRUCT_C. */
    uint32_t tuple = cb_type(&b, 23 /*STRUCT*/, 0, 0, 0, cb_sym(&b, "$tuple_2560"),
                             TB_NONE, TB_NONE, start, 2);
    uint32_t param = cb_field(&b, cb_sym(&b, "pair"), tuple, 0, 0);
    uint32_t fn = cb_func(&b, "first", "first", i32, param, 1, 0, TB_NONE);
    b.funcs[fn].pod_index = b.pod_count;
    cb_inst(&b, 50 /*VAR*/, 0, 0, tuple, b.fields[param].name_sym, 0, 0, TB_NONE);
    cb_inst(&b, 16 /*EXTRACT*/, 0, 1, i32, 0, 0, 0, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);
    cb_block(&b, cb_extra(&b, 2), 1, 1);
    b.pods[b.pod_count++] = (test_cbpir_pod){fn, 0, 1, 0, 3, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
    kova_llvm_bridge_pir_options opts = {0, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "seed_tuple.pir"};
    pir_compile_and_verify(directory, "seed_tuple", blob, sz, &opts, 0,
                           KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, "type { i32, %keel.text }");
    free(blob);
}

static void test_pir_transparent_markers(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "transparent_demo");
    uint32_t scalar = cb_type(&b, 15 /*F32*/, 0, 0, 4, cb_sym(&b, "f32"), TB_NONE, TB_NONE, 0, 0);
    uint32_t marker = cb_type(&b, 23 /*STRUCT*/, 0, 0, 1, cb_sym(&b, "Marker"), TB_NONE, TB_NONE, 0, 0);
    /* Even stale alignment requests must not enlarge the C ABI packing buffer's payload. */
    uint32_t start = cb_field(&b, cb_sym(&b, "before"), marker, 0, 0);
    cb_field(&b, cb_sym(&b, "value"), scalar, 32, 0);
    cb_field(&b, cb_sym(&b, "after"), marker, 0, 0);
    uint32_t wrap = cb_type(&b, 23 /*STRUCT*/, 4 /*TRANSPARENT*/, 0, 64, cb_sym(&b, "WrapF32"),
                            TB_NONE, TB_NONE, start, 3);
    uint32_t param = cb_field(&b, cb_sym(&b, "w"), wrap, 0, 0);
    uint32_t take = cb_func(&b, "take_transparent", "take_transparent", wrap, param, 1, 1 /*EXTERN*/, TB_NONE);
    uint32_t fn = cb_func(&b, "roundtrip", "roundtrip", scalar, param, 1, 0, TB_NONE);
    b.funcs[fn].pod_index = b.pod_count;
    cb_inst(&b, 50 /*VAR*/, 0, 0, wrap, b.fields[param].name_sym, 0, 0, TB_NONE);
    cb_inst(&b, 71 /*FIELD*/, 0, 1, marker, 0, 2, b.fields[start + 2].name_sym, TB_NONE);
    cb_inst(&b, 16 /*EXTRACT*/, 0, 2, scalar, 0, 1, 0, TB_NONE);
    uint32_t fields = cb_extra(&b, 1);
    cb_extra(&b, 2);
    cb_extra(&b, 1);
    cb_inst(&b, 15 /*AGGREGATE*/, 0, 3, wrap, fields, 3, 0, TB_NONE);
    cb_inst(&b, 13 /*CALL*/, 0, 4, wrap, cb_extra(&b, 3), 1, take, TB_NONE);
    cb_inst(&b, 71 /*FIELD*/, 0, 5, scalar, 4, 1, b.fields[start + 1].name_sym, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 5, 0, 0, TB_NONE);
    cb_block(&b, cb_extra(&b, 6), 1, 1);
    b.pods[b.pod_count++] = (test_cbpir_pod){fn, 0, 1, 0, 7, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
    kova_llvm_bridge_pir_options opts = {0, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "transparent.pir"};
    pir_compile_and_verify(directory, "transparent", blob, sz, &opts, 0,
                           KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, "%struct.WrapF32 = type { float }");
    free(blob);
}

/* Test 3: $poly VTables + MAKE_DYN + DYN_CALL + TLS + Atomics */
static void test_pir_poly_tls_atomics(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "poly_tls");
    uint32_t t_void = cb_type(&b, 1 /*VOID*/, 0, 0, 1, cb_sym(&b, "void"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_bool = cb_type(&b, 2 /*BOOL*/, 0, 0, 1, cb_sym(&b, "bool"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_i64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_u64 = cb_type(&b, 11 /*U64*/, 0, 0, 8, cb_sym(&b, "u64"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_ptr_i64 = cb_type(&b, 32 /*PTR_MUT*/, 0, 0, 8, TB_NONE, t_i64, TB_NONE, 0, 0);
    uint32_t f_val = cb_field(&b, cb_sym(&b, "val"), t_i64, 8, 0);
    uint32_t t_counter = cb_type(&b, 23 /*STRUCT*/, 0, 0, 8, cb_sym(&b, "Counter"),
                                 TB_NONE, TB_NONE, f_val, 1);
    uint32_t sym_greeter = cb_sym(&b, "Greeter");
    uint32_t t_dyn = cb_type(&b, 36 /*DYN*/, (1u << 4) /*PRIVATE_TRAIT*/, 0, 8, sym_greeter,
                             TB_NONE, TB_NONE, 0, 0);

    uint32_t p_self = cb_field(&b, cb_sym(&b, "self"), t_counter, 8, 0);
    uint32_t p_ptr = cb_field(&b, cb_sym(&b, "p"), t_ptr_i64, 8, 0);
    uint32_t fn_greet = cb_func(&b, "Counter.greet", "kova_fn_Counter.greet", t_i64, p_self, 1,
                                (1u << 4) /*NO_SUSPEND*/, TB_NONE);
    uint32_t fn_dtor = cb_func(&b, "tls_dtor", "kova_fn_tls_dtor", t_void, p_ptr, 1, 0, TB_NONE);
    uint32_t fn_tls = cb_func(&b, "$tls.counter", "kova_fn_$tls.counter", t_ptr_i64, 0, 0,
                              (1u << 0) /*EXTERN*/ | (1u << 18) /*TLS_CELL*/, fn_dtor);
    uint32_t fn_entry = cb_func(&b, "exercise", "kova_fn_exercise", t_bool, p_self, 1, 0, TB_NONE);

    /* VTABLE global (private trait) */
    uint32_t vt_methods = cb_extra(&b, fn_greet);
    uint32_t g_vt = b.global_count++;
    b.globals[g_vt] = (test_cbpir_global){
        1 /*VTABLE*/, 1 /*PRIVATE_TRAIT*/, 0, cb_sym(&b, "vt_counter_greeter"),
        sym_greeter, t_counter, vt_methods, 1, 0
    };
    /* TLS global */
    uint32_t tls_dtor_extra = cb_extra(&b, fn_dtor);
    uint32_t g_tls = b.global_count++;
    b.globals[g_tls] = (test_cbpir_global){
        3 /*TLS*/, 2 /*HAS_DTOR*/, 0, b.funcs[fn_tls].name_sym,
        b.funcs[fn_dtor].name_sym, t_i64, tls_dtor_extra, 1, 0
    };

    /* Pod 0: Counter.greet(self) -> self.val */
    uint32_t i0 = b.inst_count, b0 = b.block_count;
    cb_inst(&b, 50 /*VAR*/, 0, 0, t_counter, b.fields[p_self].name_sym, 0, 0, TB_NONE);
    cb_inst(&b, 71 /*FIELD*/, 0, 1, t_i64, 0, 0, b.fields[f_val].name_sym, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);
    uint32_t s0 = cb_extra(&b, 2);
    cb_block(&b, s0, 1, 1);
    b.funcs[fn_greet].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_greet, b0, 1, i0, 3, 0, 0, 0, 0, TB_NONE, 0, 0};

    /* Pod 1: tls_dtor(p) -> ret void */
    uint32_t i1 = b.inst_count, b1 = b.block_count;
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, TB_NONE, 0, 0, TB_NONE);
    uint32_t s1 = cb_extra(&b, 0);
    cb_block(&b, s1, 1, 1);
    b.funcs[fn_dtor].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_dtor, b1, 1, i1, 1, 0, 0, 0, 0, TB_NONE, 0, 0};

    /* Pod 2: exercise(self) -> MAKE_DYN + DYN_CALL(dyn_sync) + TLS + all atomic ops */
    uint32_t sym_u64 = cb_sym(&b, "u64");
    uint32_t c_zero_idx = cb_const_int(&b, 0, t_i64);
    uint32_t c_u64_1 = cb_const_int(&b, 1, t_u64);
    uint32_t c_u64_2 = cb_const_int(&b, 2, t_u64);
    uint32_t c_u64_0 = cb_const_int(&b, 0, t_u64);
    uint32_t i2 = b.inst_count, b2 = b.block_count;
    /* 0: VAR self */
    cb_inst(&b, 50 /*VAR*/, 0, 0, t_counter, b.fields[p_self].name_sym, 0, 0, TB_NONE);
    /* 1: MAKE_DYN */
    cb_inst(&b, 95 /*MAKE_DYN*/, 0, 1, t_dyn, 0, g_vt, t_counter, TB_NONE);
    /* 2: DYN_CALL Greeter[0] -> i64 */
    uint32_t dc_s = cb_extra(&b, 4 /*XTAG_SYM*/); cb_extra(&b, sym_greeter);
    cb_extra(&b, 5 /*XTAG_CONST*/); cb_extra(&b, c_zero_idx);
    cb_extra(&b, 2 /*XTAG_TYPE*/); cb_extra(&b, t_i64);
    cb_extra(&b, 1 /*XTAG_VALUE*/); cb_extra(&b, 1);
    cb_inst(&b, 96 /*DYN_CALL*/, (1u << 6) /*DYN_SYNC*/, 2, t_i64, dc_s, 8, 0, TB_NONE);
    /* 3: CALL $tls.counter() -> ptr_mut:i64 */
    cb_inst(&b, 13 /*CALL*/, 0, 3, t_ptr_i64, 0, 0, fn_tls, TB_NONE);
    /* 4: ATOMIC_SPIN_HINT */
    cb_inst(&b, 109 /*SPIN_HINT*/, 0, TB_NONE, t_void, 0, 0, 0, TB_NONE);
    /* 5: ATOMIC_FENCE seq_cst */
    cb_inst(&b, 108 /*FENCE*/, (5u << 3), TB_NONE, t_void, 0, 0, 0, TB_NONE);
    /* 6: ATOMIC_FENCE compiler_fence acq_rel */
    cb_inst(&b, 108 /*FENCE*/, (4u << 3) | (1u << 11) /*SCOPED*/, TB_NONE, t_void, 1, 0, 0, TB_NONE);
    /* 7: ATOMIC_LOAD acquire u64 */
    cb_inst(&b, 104 /*ATOMIC_LOAD*/, (2u << 3) | (1u << 12), 7, t_u64, 3, sym_u64, 0, TB_NONE);
    /* 8: ATOMIC_STORE release u64 */
    cb_inst(&b, 105 /*ATOMIC_STORE*/, (3u << 3) | (1u << 12), TB_NONE, t_void, 3, 7, sym_u64, TB_NONE);
    /* 9: CONST u64 1 */
    cb_inst(&b, 3 /*CONST*/, 0, 9, t_u64, c_u64_1, 0, 0, TB_NONE);
    /* 10: ATOMIC_RMW add acq_rel */
    cb_inst(&b, 106 /*ATOMIC_RMW*/, (4u << 3) | (1u << 12), 10, t_u64, 3, 9, 2 /*RMW_ADD*/, TB_NONE);
    /* 11: CONST u64 2 */
    cb_inst(&b, 3 /*CONST*/, 0, 11, t_u64, c_u64_2, 0, 0, TB_NONE);
    /* 12: CONST u64 0 (discard out_addr) */
    cb_inst(&b, 3 /*CONST*/, 0, 12, t_u64, c_u64_0, 0, 0, TB_NONE);
    /* 13: ATOMIC_CMPXCHG weak acq_rel / acquire */
    uint32_t cx_s = cb_extra(&b, 3); cb_extra(&b, 10); cb_extra(&b, 11); cb_extra(&b, 12);
    cb_inst(&b, 107 /*ATOMIC_CMPXCHG*/, (4u << 3) | (1u << 14) /*AUX_A weak*/, 13, t_bool,
            cx_s, sym_u64, 2 /*ACQUIRE*/, TB_NONE);
    /* 14: RETURN cmpxchg result */
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 13, 0, 0, TB_NONE);

    uint32_t s2 = cb_extra(&b, 2); cb_extra(&b, 3); cb_extra(&b, 4); cb_extra(&b, 5);
    cb_extra(&b, 6); cb_extra(&b, 7); cb_extra(&b, 8); cb_extra(&b, 10); cb_extra(&b, 14);
    cb_block(&b, s2, 9, 1);
    b.funcs[fn_entry].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_entry, b2, 1, i2, 15, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, (1u << 1) /*HAS_TLS*/, pkg, TB_NONE, &sz);
    kova_llvm_bridge_pir_options opts = {
        0, KOVA_LLVM_BRIDGE_PIR_FLAG_DEFINES_VTABLES, KOVA_LLVM_BRIDGE_SANITIZER_NONE,
        0, NULL, "poly_tls.pir"
    };
    pir_compile_and_verify(directory, "poly_tls_atomics", blob, sz, &opts, 2,
                           KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, "keel_vthunk_vt_counter_greeter");
    free(blob);
}

/* Test 4: Multi-CGU shard_fn_ids subset lowering + concurrent thread-safety smoke test */
#ifndef _WIN32
typedef struct {
    const uint8_t *blob;
    size_t size;
    uint32_t fn_id;
    uint32_t flags;
    const char *directory;
    int idx;
    int ok;
} pir_thread_arg;

static void *pir_shard_worker(void *raw)
{
    pir_thread_arg *arg = (pir_thread_arg *)raw;
    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_cgu *cgu = NULL;
    kova_llvm_bridge_error local_err;
    memset(&local_err, 0, sizeof(local_err));
    if (kova_llvm_bridge_cgu_create(&cgu_opts, &cgu, &local_err) != KOVA_LLVM_BRIDGE_OK) {
        return NULL;
    }
    kova_llvm_bridge_pir_options pir_opts = {
        2, arg->flags, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 1, &arg->fn_id, "shard.pir"
    };
    if (test_lower_pir(cgu, arg->blob, arg->size, &pir_opts, &local_err) != KOVA_LLVM_BRIDGE_OK) {
        kova_llvm_bridge_cgu_destroy(cgu);
        return NULL;
    }
    if (kova_llvm_bridge_cgu_optimize_sanitized(cgu, 2, KOVA_LLVM_BRIDGE_SANITIZER_NONE, &local_err) != KOVA_LLVM_BRIDGE_OK) {
        kova_llvm_bridge_cgu_destroy(cgu);
        return NULL;
    }
    char obj[4096], name[64];
    snprintf(name, sizeof(name), "pir_shard_t%d.o", arg->idx);
    make_path(obj, sizeof(obj), arg->directory, name);
    if (kova_llvm_bridge_cgu_emit_object(cgu, obj, NULL, &local_err) == KOVA_LLVM_BRIDGE_OK) {
        (void)remove(obj);
        arg->ok = 1;
    }
    kova_llvm_bridge_cgu_destroy(cgu);
    return NULL;
}
#endif

static void test_pir_sharding_and_threads(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "shard_demo");
    uint32_t t_i64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
    uint32_t p_x = cb_field(&b, cb_sym(&b, "x"), t_i64, 8, 0);
    uint32_t f0 = cb_func(&b, "fn_a", "kova_fn_fn_a", t_i64, p_x, 1, 0, TB_NONE);
    uint32_t f1 = cb_func(&b, "fn_b", "kova_fn_fn_b", t_i64, p_x, 1, 0, TB_NONE);
    uint32_t c7 = cb_const_int(&b, 7, t_i64);

    /* fn_a(x) -> x + 7 */
    uint32_t i0 = b.inst_count, b0 = b.block_count;
    cb_inst(&b, 50 /*VAR*/, 0, 0, t_i64, b.fields[p_x].name_sym, 0, 0, TB_NONE);
    cb_inst(&b, 3 /*CONST*/, 0, 1, t_i64, c7, 0, 0, TB_NONE);
    cb_inst(&b, 7 /*ADD*/, 0, 2, t_i64, 0, 1, 0, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 2, 0, 0, TB_NONE);
    uint32_t s0 = cb_extra(&b, 3);
    cb_block(&b, s0, 1, 1);
    b.funcs[f0].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){f0, b0, 1, i0, 4, 0, 0, 0, 0, TB_NONE, 0, 0};

    /* fn_b(x) -> fn_a(x) */
    uint32_t i1 = b.inst_count, b1 = b.block_count;
    cb_inst(&b, 50 /*VAR*/, 0, 0, t_i64, b.fields[p_x].name_sym, 0, 0, TB_NONE);
    uint32_t cs = cb_extra(&b, 0);
    cb_inst(&b, 13 /*CALL*/, 0, 1, t_i64, cs, 1, f0, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);
    uint32_t s1 = cb_extra(&b, 2);
    cb_block(&b, s1, 1, 1);
    b.funcs[f1].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){f1, b1, 1, i1, 3, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);

    /* Verify Shard 1 defines fn_b and only declares fn_a */
    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_cgu *cgu = create(&cgu_opts);
    uint32_t shard1[1] = {f1};
    kova_llvm_bridge_pir_options pir_opts = {
        0, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 1, shard1, "shard1.pir"
    };
    STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_OK);
    char ir_path[4096];
    make_path(ir_path, sizeof(ir_path), directory, "pir_shard1.ll");
    STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, ir_path, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(file_contains(ir_path, "declare noundef i64 @kova_fn_fn_a(i64 noundef)",
                        strlen("declare noundef i64 @kova_fn_fn_a(i64 noundef)")));
    CHECK(file_contains(ir_path, "define hidden noundef i64 @kova_fn_fn_b(i64 noundef",
                        strlen("define hidden noundef i64 @kova_fn_fn_b(i64 noundef")));
    CHECK(remove(ir_path) == 0);
    kova_llvm_bridge_cgu_destroy(cgu);

#ifndef _WIN32
    /* Concurrent 4-thread smoke test sharing one immutable CBPIR blob */
    pthread_t threads[4];
    pir_thread_arg args[4];
    pthread_attr_t attr;
    CHECK(pthread_attr_init(&attr) == 0);
    CHECK(pthread_attr_setstacksize(&attr, 8u * 1024u * 1024u) == 0);
    for (int i = 0; i < 4; ++i) {
        args[i].blob = blob;
        args[i].size = sz;
        args[i].fn_id = (i % 2 == 0) ? f0 : f1;
        args[i].flags = (i == 0) ? KOVA_LLVM_BRIDGE_PIR_FLAG_DEFINES_VTABLES : 0u;
        args[i].directory = directory;
        args[i].idx = i;
        args[i].ok = 0;
        CHECK(pthread_create(&threads[i], &attr, pir_shard_worker, &args[i]) == 0);
    }
    for (int i = 0; i < 4; ++i) {
        CHECK(pthread_join(threads[i], NULL) == 0);
        CHECK(args[i].ok == 1);
    }
    CHECK(pthread_attr_destroy(&attr) == 0);
#endif
    free(blob);
}

/* Test 5: DWARF v5 LineTablesOnly + Stackless Coroutine (MAY_SUSPEND + YIELD + CoroSplit + ASan) */
static void test_pir_dwarf_and_stackless(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "async_dwarf");
    uint32_t t_void = cb_type(&b, 1 /*VOID*/, 0, 0, 1, cb_sym(&b, "void"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_i64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);

    b.files[b.file_count++] = (test_cbpir_file){cb_sym(&b, "@project/src/async_worker.kova"), 0};
    b.spans[b.span_count++] = (test_cbpir_span){12, 1, 0};
    b.spans[b.span_count++] = (test_cbpir_span){14, 5, 0};
    b.spans[b.span_count++] = (test_cbpir_span){15, 5, 0};

    uint32_t p_x = cb_field(&b, cb_sym(&b, "x"), t_i64, 8, 0);
    uint32_t fn_cleanup = cb_func(&b, "cleanup_noop", "kova_fn_cleanup_noop", t_void, 0, 0, 0, TB_NONE);
    uint32_t fn_worker = cb_func(&b, "async_worker", "kova_fn_async_worker", t_i64, p_x, 1,
                                 (1u << 3) /*MAY_SUSPEND*/ | (1u << 5) /*HAS_DEFER*/ | (1u << 6) /*PINNED*/,
                                 TB_NONE);
    b.funcs[fn_worker].decl_span = 0;

    /* Pod 0: cleanup_noop() */
    uint32_t i0 = b.inst_count, b0 = b.block_count;
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, TB_NONE, 0, 0, 0);
    uint32_t s0 = cb_extra(&b, 0);
    cb_block(&b, s0, 1, 1);
    b.funcs[fn_cleanup].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_cleanup, b0, 1, i0, 1, 0, 3, 0, 0, 0, 0, 0};

    /* Pod 1: async_worker(x) -> DEFER(cleanup_noop); SUSPEND_YIELD; RETURN x + 42 */
    uint32_t c42 = cb_const_int(&b, 42, t_i64);
    uint32_t i1 = b.inst_count, b1 = b.block_count;
    /* 0: CALL cleanup_noop (inside defer block 1) */
    cb_inst(&b, 13 /*CALL*/, 0, TB_NONE, t_void, 0, 0, fn_cleanup, 1);
    /* 1: DEFER block 1 */
    cb_inst(&b, 64 /*DEFER*/, 0, TB_NONE, TB_NONE, 1, 0, 0, 1);
    /* 2: SUSPEND_YIELD */
    cb_inst(&b, 110 /*SUSPEND_YIELD*/, 0, TB_NONE, t_void, 0, 0, TB_NONE, 1);
    /* 3: VAR x */
    cb_inst(&b, 50 /*VAR*/, 0, 3, t_i64, b.fields[p_x].name_sym, 0, 0, 2);
    /* 4: CONST 42 */
    cb_inst(&b, 3 /*CONST*/, 0, 4, t_i64, c42, 0, 0, 2);
    /* 5: ADD x + 42 */
    cb_inst(&b, 7 /*ADD*/, 0, 5, t_i64, 3, 4, 0, 2);
    /* 6: RETURN */
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 5, 0, 0, 2);

    /* block 0 (entry): DEFER, SUSPEND_YIELD, RETURN */
    uint32_t w0 = cb_extra(&b, 1); cb_extra(&b, 2); cb_extra(&b, 6);
    cb_block(&b, w0, 3, 1);
    /* block 1 (defer body): CALL cleanup_noop */
    uint32_t w1 = cb_extra(&b, 0);
    cb_block(&b, w1, 1, 2);

    b.funcs[fn_worker].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_worker, b1, 2, i1, 7, 0, 3, 0, 0, 0, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, (1u << 2) /*HAS_CORO*/, pkg, TB_NONE, &sz);

    /* 5a: DWARF v5 LineTablesOnly + CoroSplit + O2 */
    kova_llvm_bridge_pir_options opts = {
        2, KOVA_LLVM_BRIDGE_PIR_FLAG_LINE_TABLES, KOVA_LLVM_BRIDGE_SANITIZER_NONE,
        0, NULL, "async_dwarf.pir"
    };
    pir_compile_and_verify(directory, "dwarf_coro_o2", blob, sz, &opts, 2,
                           KOVA_LLVM_BRIDGE_SANITIZER_NONE, 1, "keel_coro_yield");

    /* 5b: DWARF v5 metadata inspection + ASan + CoroSplit */
    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_cgu *cgu = create(&cgu_opts);
    char ir_path[4096], obj_path[4096];
    make_path(ir_path, sizeof(ir_path), directory, "pir_dwarf_asan.ll");
    make_path(obj_path, sizeof(obj_path), directory, "pir_dwarf_asan.o");
    STATUS(test_lower_pir(cgu, blob, sz, &opts, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, ir_path, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(file_contains(ir_path, "DICompileUnit", strlen("DICompileUnit")));
    CHECK(file_contains(ir_path, "LineTablesOnly", strlen("LineTablesOnly")));
    CHECK(file_contains(ir_path, "kova_fn_async_worker", strlen("kova_fn_async_worker")));
    CHECK(file_contains(ir_path, "keel_coro_yield", strlen("keel_coro_yield")));
    CHECK(file_contains(ir_path, "keel_cancel_shield_enter", strlen("keel_cancel_shield_enter")));
    CHECK(remove(ir_path) == 0);
    STATUS(kova_llvm_bridge_cgu_optimize_sanitized(cgu, 2, KOVA_LLVM_BRIDGE_SANITIZER_ADDRESS, &error),
           KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_object(cgu, obj_path, NULL, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(remove(obj_path) == 0);
    kova_llvm_bridge_cgu_destroy(cgu);
    free(blob);
}

static void test_pir_coff_comdat_linkage(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "rt.coff_comdat_demo");
    uint32_t t_void = cb_type(&b, 1 /*VOID*/, 0, 0, 1, cb_sym(&b, "void"),
                              TB_NONE, TB_NONE, 0, 0);
    uint32_t helper = cb_func(&b, "helper", "kova_fn_coff_helper", t_void,
                              0, 0, 0, TB_NONE);
    uint32_t exported = cb_func(&b, "exported", "kova_fn_coff_exported", t_void,
                                0, 0, 0, TB_NONE);
    b.funcs[exported].export_sym = cb_sym(&b, "keel_coff_exported");

    for (uint32_t fn = 0; fn < 2; ++fn) {
        uint32_t inst_start = b.inst_count;
        cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, TB_NONE, 0, 0, TB_NONE);
        uint32_t extra_start = cb_extra(&b, 0);
        uint32_t block = cb_block(&b, extra_start, 1, 1);
        b.funcs[fn].pod_index = b.pod_count;
        b.pods[b.pod_count++] = (test_cbpir_pod){fn, block, 1, inst_start, 1,
                                                 0, 0, 0, 0, TB_NONE, 0, 0};
    }

    size_t blob_size = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &blob_size);
    const kova_llvm_bridge_cgu_options cgu_opts = {
#if defined(__aarch64__) || defined(_M_ARM64)
        {KOVA_LLVM_BRIDGE_NATIVE, "aarch64-pc-windows-msvc"}, 0, 1, NULL
#else
        {KOVA_LLVM_BRIDGE_NATIVE, "x86_64-pc-windows-msvc"}, 0, 1, NULL
#endif
    };
    const uint32_t shard_ids[] = {helper, exported};
    const uint32_t modes[] = {
        0,
        KOVA_LLVM_BRIDGE_PIR_FLAG_EXPORT_ONLY | KOVA_LLVM_BRIDGE_PIR_FLAG_PACKAGE_OBJECT,
    };

    for (size_t mode = 0; mode < sizeof(modes) / sizeof(modes[0]); ++mode) {
        kova_llvm_bridge_cgu *cgu = NULL;
        kova_llvm_bridge_status create_status =
            kova_llvm_bridge_cgu_create(&cgu_opts, &cgu, &error);
        if (create_status == KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET) {
            free(blob);
            return;
        }
        check_status(create_status, KOVA_LLVM_BRIDGE_OK, __LINE__);
        kova_llvm_bridge_pir_options pir_opts = {
            0, modes[mode], KOVA_LLVM_BRIDGE_SANITIZER_NONE,
            mode == 0 ? 2u : 0u, mode == 0 ? shard_ids : NULL, "coff_comdat.pir"
        };
        char ir_path[4096];
        snprintf(ir_path, sizeof(ir_path), "%s/pir_coff_comdat_%zu.ll", directory, mode);
        STATUS(test_lower_pir(cgu, blob, blob_size, &pir_opts, &error),
               KOVA_LLVM_BRIDGE_OK);
        STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, ir_path, &error), KOVA_LLVM_BRIDGE_OK);
        CHECK(file_contains(ir_path, "$kova_fn_coff_helper = comdat any",
                            strlen("$kova_fn_coff_helper = comdat any")));
        CHECK(file_contains(ir_path, "define weak_odr hidden void @kova_fn_coff_helper",
                            strlen("define weak_odr hidden void @kova_fn_coff_helper")));
        CHECK(file_contains(ir_path, "$keel_coff_exported = comdat any",
                            strlen("$keel_coff_exported = comdat any")));
        CHECK(file_contains(ir_path, "define weak_odr void @keel_coff_exported",
                            strlen("define weak_odr void @keel_coff_exported")));
        CHECK(remove(ir_path) == 0);
        kova_llvm_bridge_cgu_destroy(cgu);
    }
    free(blob);
}

/* Test 6: Malformed/truncated/invalid CBPIR blob fail-closed rejection */
static void test_pir_malformed_rejection(void)
{
    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_pir_options pir_opts = {
        0, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "bad.pir"
    };
    uint8_t small_buf[16];
    memset(small_buf, 0, sizeof(small_buf));

    /* NULL blob / zero size / NULL options -> INVALID_ARGUMENT */
    kova_llvm_bridge_cgu *cgu = create(&cgu_opts);
    /* Invalid plan descriptors must leave the CGU available for a retry. */
    const kova_llvm_bridge_pgo_plan_v2 bad_plans[] = {
        {1, 0, NULL, 0}, {2, 4, small_buf, sizeof(small_buf)},
        {2, 1, NULL, 1}, {2, 2, small_buf, 0}
    };
    STATUS(kova_llvm_bridge_cgu_lower_pir_profiled(cgu, small_buf, sizeof(small_buf),
           &pir_opts, NULL, NULL, &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    for (size_t i = 0; i < sizeof(bad_plans) / sizeof(bad_plans[0]); ++i) {
        STATUS(kova_llvm_bridge_cgu_lower_pir_profiled(cgu, small_buf, sizeof(small_buf),
               &pir_opts, NULL, &bad_plans[i], &error), KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    }
    STATUS(kova_llvm_bridge_cgu_lower_pir(cgu, NULL, 400, &pir_opts, &error),
           KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    /* State transitioned to Finished after failed lower_pir -> INVALID_STATE */
    STATUS(kova_llvm_bridge_cgu_lower_pir(cgu, small_buf, sizeof(small_buf), &pir_opts, &error),
           KOVA_LLVM_BRIDGE_INVALID_STATE);
    kova_llvm_bridge_cgu_destroy(cgu);

    /* Truncated blob -> INVALID_IR */
    cgu = create(&cgu_opts);
    STATUS(kova_llvm_bridge_cgu_lower_pir(cgu, small_buf, sizeof(small_buf), &pir_opts, &error),
           KOVA_LLVM_BRIDGE_INVALID_IR);
    kova_llvm_bridge_cgu_destroy(cgu);

    /* Reject both constant and runtime i64 operands in [1]i8 before storage. */
    for (int runtime = 0; runtime <= 1; ++runtime) {
        cbpir_builder a;
        cb_init(&a);
        uint32_t pkg_id = cb_sym(&a, "bad_array");
        uint32_t byte = cb_type(&a, 3, 0, 0, 1, cb_sym(&a, "i8"), TB_NONE, TB_NONE, 0, 0);
        uint32_t wide = cb_type(&a, 6, 0, 0, 8, cb_sym(&a, "i64"), TB_NONE, TB_NONE, 0, 0);
        uint32_t one = cb_const_int(&a, 1, wide);
        uint32_t arr = cb_type(&a, 28, 0, 0, 1, cb_sym(&a, "[1]i8"), byte, one, 0, 0);
        uint32_t x = cb_sym(&a, "x");
        uint32_t param = cb_field(&a, x, wide, 8, 0);
        uint32_t fn = cb_func(&a, "bad", "bad", arr, param, 1, 0, TB_NONE);
        cb_inst(&a, runtime ? 50 /* VAR */ : 3 /* CONST */, 0, 0, wide, runtime ? x : one, 0, 0, TB_NONE);
        uint32_t args = cb_extra(&a, 2);
        cb_extra(&a, arr);
        cb_extra(&a, 1);
        cb_extra(&a, 0);
        cb_inst(&a, 73 /* ARRAY_LIT */, 0, 1, arr, args, 4, 0, TB_NONE);
        cb_inst(&a, 20 /* RETURN */, 0, TB_NONE, arr, 1, 0, 0, TB_NONE);
        uint32_t entry = cb_extra(&a, 2);
        cb_block(&a, entry, 1, 1);
        a.funcs[fn].pod_index = 0;
        a.pods[a.pod_count++] = (test_cbpir_pod){fn, 0, 1, 0, 3, 0, 0, 0, 0, TB_NONE, 0, 0};
        size_t len = 0;
        uint8_t *blob = cb_serialize(&a, 0, pkg_id, TB_NONE, &len);
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, len, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "ARRAY_LIT element type mismatch") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

    /* Build a valid minimal blob and corrupt it in several ways */
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "bad_demo");
    size_t sz = 0;
    uint8_t *valid = cb_serialize(&b, 0, pkg, TB_NONE, &sz);

    /* Bad magic */
    uint8_t *bad = malloc(sz);
    CHECK(bad != NULL);
    memcpy(bad, valid, sz);
    bad[0] ^= 0xFFu;
    cgu = create(&cgu_opts);
    STATUS(kova_llvm_bridge_cgu_lower_pir(cgu, bad, sz, &pir_opts, &error),
           KOVA_LLVM_BRIDGE_INVALID_IR);
    CHECK(strstr(error.message, "magic") != NULL);
    kova_llvm_bridge_cgu_destroy(cgu);

    /* Bad version */
    memcpy(bad, valid, sz);
    bad[4] = 99;
    cgu = create(&cgu_opts);
    STATUS(kova_llvm_bridge_cgu_lower_pir(cgu, bad, sz, &pir_opts, &error),
           KOVA_LLVM_BRIDGE_INVALID_IR);
    CHECK(strstr(error.message, "version") != NULL);
    kova_llvm_bridge_cgu_destroy(cgu);

    /* Unaligned pointer */
    uint8_t *unaligned = malloc(sz + 8);
    CHECK(unaligned != NULL);
    memcpy(unaligned + 1, valid, sz);
    cgu = create(&cgu_opts);
    STATUS(kova_llvm_bridge_cgu_lower_pir(cgu, unaligned + 1, sz, &pir_opts, &error),
           KOVA_LLVM_BRIDGE_INVALID_IR);
    kova_llvm_bridge_cgu_destroy(cgu);

    /* Out-of-bounds shard_fn_id */
    uint32_t oob_id = 9999u;
    kova_llvm_bridge_pir_options bad_shard = {
        0, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 1, &oob_id, "oob.pir"
    };
    cgu = create(&cgu_opts);
    STATUS(test_lower_pir(cgu, valid, sz, &bad_shard, &error),
           KOVA_LLVM_BRIDGE_INVALID_IR);
    kova_llvm_bridge_cgu_destroy(cgu);

    /* A01a: null analysis must be rejected cleanly with INVALID_ARGUMENT */
    cgu = create(&cgu_opts);
    STATUS(kova_llvm_bridge_cgu_lower_pir(cgu, valid, sz, &pir_opts, &error),
           KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
    CHECK(strstr(error.message, "missing required Kova CguAnalysisV1") != NULL);
    kova_llvm_bridge_cgu_destroy(cgu);

    /* P0 #3 + P1 #6: malformed CAbiPlanV1 (arity mismatch & piece overflow) rejected cleanly */
    {
        cbpir_builder cb;
        cb_init(&cb);
        uint32_t cpkg = cb_sym(&cb, "bad_cabi");
        uint32_t ti64 = cb_type(&cb, 6 /*I64*/, 0, 0, 8, cb_sym(&cb, "i64"), TB_NONE, TB_NONE, 0, 0);
        uint32_t p0 = cb_field(&cb, cb_sym(&cb, "x"), ti64, 8, 0);
        cb_func(&cb, "ext_fn", "ext_fn", ti64, p0, 1, 1u /*EXTERN*/, TB_NONE);
        size_t csz = 0;
        uint8_t *cblob = cb_serialize(&cb, 0, cpkg, TB_NONE, &csz);
        test_cgu_an_owner co = test_an_build(cblob, csz);
        /* P0 #3: param_count=0 for a 1-param extern function */
        co.sigs[0].param_count = 0;
        cgu = create(&cgu_opts);
        STATUS(kova_llvm_bridge_cgu_set_c_abi_plan(cgu, &co.cabi, &error), KOVA_LLVM_BRIDGE_OK);
        STATUS(kova_llvm_bridge_cgu_lower_pir_analyzed(cgu, cblob, csz, &pir_opts, &co.an, &error),
               KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
        CHECK(strstr(error.message, "function signature mismatch") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        test_an_free(&co);

        /* P1 #6: F64 piece (width=8) with layout_size=1 */
        co = test_an_build(cblob, csz);
        co.pieces[0].kind = KOVA_CABI_PIECE_F64;
        co.pieces[0].width = 8;
        co.args[0].layout_size = 1;
        cgu = create(&cgu_opts);
        STATUS(kova_llvm_bridge_cgu_set_c_abi_plan(cgu, &co.cabi, &error),
               KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
        CHECK(strstr(error.message, "piece exceeds arg layout_size") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        test_an_free(&co);

        /* R2 #5a: ORIG_TY piece with oversized LLVM type (i64=8B) inside layout_size=1 */
        co = test_an_build(cblob, csz);
        co.pieces[0].kind = KOVA_CABI_PIECE_ORIG_TY;
        co.pieces[0].count = 1;
        co.pieces[0].width = 1;
        co.pieces[0].offset = 0;
        co.pieces[0].type_id = ti64;
        co.args[0].layout_size = 1;
        cgu = create(&cgu_opts);
        STATUS(kova_llvm_bridge_cgu_set_c_abi_plan(cgu, &co.cabi, &error), KOVA_LLVM_BRIDGE_OK);
        STATUS(kova_llvm_bridge_cgu_lower_pir_analyzed(cgu, cblob, csz, &pir_opts, &co.an, &error),
               KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "ORIG_TY piece alloc size exceeds arg layout_size") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        test_an_free(&co);

        /* R2 #5b: non-HFA piece with count=2 */
        co = test_an_build(cblob, csz);
        co.pieces[0].kind = KOVA_CABI_PIECE_INT;
        co.pieces[0].count = 2;
        co.pieces[0].width = 8;
        co.args[0].layout_size = 8;
        cgu = create(&cgu_opts);
        STATUS(kova_llvm_bridge_cgu_set_c_abi_plan(cgu, &co.cabi, &error),
               KOVA_LLVM_BRIDGE_INVALID_ARGUMENT);
        CHECK(strstr(error.message, "invalid piece width/count/type") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        test_an_free(&co);
        free(cblob);
    }

    free(unaligned);
    free(bad);
    free(valid);
}

typedef struct {
    cbpir_builder b;
    uint32_t pkg_sym;
    uint32_t t_i64;
    uint32_t t_str;
    uint32_t t_bytes;
    uint32_t t_ptr_u8;
    uint32_t t_ptr_mut_u8;
    uint32_t cstr_off;
    uint32_t tail_off;
} pir_const_fixture;

static void pir_init_const_fixture(pir_const_fixture *f, int empty_strtab)
{
    memset(f, 0, sizeof(*f));
    cb_init(&f->b);
    if (empty_strtab) {
        f->pkg_sym = TB_NONE;
        f->t_i64 = cb_type(&f->b, 6 /*I64*/, 0, 0, 8, TB_NONE, TB_NONE, TB_NONE, 0, 0);
        uint32_t t_u8 = cb_type(&f->b, 8 /*U8*/, 0, 0, 1, TB_NONE, TB_NONE, TB_NONE, 0, 0);
        f->t_str = cb_type(&f->b, 18 /*STRING*/, 0, 0, 8, TB_NONE, TB_NONE, TB_NONE, 0, 0);
        f->t_bytes = cb_type(&f->b, 19 /*BYTES*/, 0, 0, 8, TB_NONE, TB_NONE, TB_NONE, 0, 0);
        f->t_ptr_u8 = cb_type(&f->b, 31 /*PTR*/, 0, 0, 8, TB_NONE, t_u8, TB_NONE, 0, 0);
        f->t_ptr_mut_u8 = cb_type(&f->b, 32 /*PTR_MUT*/, 0, 0, 8, TB_NONE, t_u8, TB_NONE, 0, 0);
        f->b.func_count = 1;
        f->b.funcs[0].name_sym = TB_NONE;
        f->b.funcs[0].link_sym = TB_NONE;
        f->b.funcs[0].export_sym = TB_NONE;
        f->b.funcs[0].ret_type = f->t_i64;
        f->b.funcs[0].decl_span = TB_NONE;
        f->b.funcs[0].tls_dtor_fn = TB_NONE;
        f->b.funcs[0].pod_index = 0;
        CHECK(f->b.strtab_len == 0);
    } else {
        f->pkg_sym = cb_sym(&f->b, "const_bounds");
        f->t_i64 = cb_type(&f->b, 6 /*I64*/, 0, 0, 8, cb_sym(&f->b, "i64"), TB_NONE, TB_NONE, 0, 0);
        uint32_t t_u8 = cb_type(&f->b, 8 /*U8*/, 0, 0, 1, cb_sym(&f->b, "u8"), TB_NONE, TB_NONE, 0, 0);
        f->t_str = cb_type(&f->b, 18 /*STRING*/, 0, 0, 8, cb_sym(&f->b, "String"), TB_NONE, TB_NONE, 0, 0);
        f->t_bytes = cb_type(&f->b, 19 /*BYTES*/, 0, 0, 8, cb_sym(&f->b, "Bytes"), TB_NONE, TB_NONE, 0, 0);
        f->t_ptr_u8 = cb_type(&f->b, 31 /*PTR*/, 0, 0, 8, cb_sym(&f->b, "ptr_u8"), t_u8, TB_NONE, 0, 0);
        f->t_ptr_mut_u8 = cb_type(&f->b, 32 /*PTR_MUT*/, 0, 0, 8, cb_sym(&f->b, "ptr_mut_u8"), t_u8, TB_NONE, 0, 0);
        uint32_t fn = cb_func(&f->b, "const_fn", "kova_fn_const_fn", f->t_i64, 0, 0, 0, TB_NONE);
        CHECK(fn == 0);
        f->b.funcs[0].pod_index = 0;

        f->cstr_off = f->b.strtab_len;
        CHECK(f->cstr_off + 9 < sizeof(f->b.strtab));
        memcpy(f->b.strtab + f->b.strtab_len, "cstr\0", 5);
        f->b.strtab_len += 5;

        /* Raw tail bytes reaching exact end of strtab with NO trailing NUL. */
        f->tail_off = f->b.strtab_len;
        memcpy(f->b.strtab + f->b.strtab_len, "tail", 4);
        f->b.strtab_len += 4;
    }

    uint32_t cid = cb_const_int(&f->b, 0, f->t_i64);
    CHECK(cid == 0);
    cb_inst(&f->b, 3 /*CONST*/, 0, 0, f->t_i64, cid, 0, 0, TB_NONE);
    cb_inst(&f->b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 0, 0, 0, TB_NONE);
    uint32_t b0s = cb_extra(&f->b, 0);
    cb_extra(&f->b, 1);
    cb_block(&f->b, b0s, 2, 1);
    f->b.pods[f->b.pod_count++] = (test_cbpir_pod){
        0, 0, 1, 0, 2, 0, 0, 0, 0, TB_NONE, 0, 0
    };
}

static void pir_check_const_case(const pir_const_fixture *f, uint32_t tid,
                                 uint64_t bits_or_off, uint32_t len_or_hi,
                                 kova_llvm_bridge_status expected_status,
                                 const char *directory, const char *tag,
                                 const char *must_contain_ir,
                                 const char *must_contain_err)
{
    cbpir_builder b = f->b;
    b.funcs[0].ret_type = tid;
    b.consts[0].bits_or_off = bits_or_off;
    b.consts[0].len_or_hi = len_or_hi;
    b.consts[0].type_id = tid;
    b.insts[0].type_id = tid;

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, f->pkg_sym, TB_NONE, &sz);
    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_pir_options pir_opts = {
        0, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "const_bounds.pir"
    };
    kova_llvm_bridge_cgu *cgu = create(&cgu_opts);
    STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error),
           expected_status);
    if (expected_status == KOVA_LLVM_BRIDGE_OK && must_contain_ir != NULL) {
        char ir_path[4096], ir_name[128];
        snprintf(ir_name, sizeof(ir_name), "pir_const_%s.ll", tag);
        make_path(ir_path, sizeof(ir_path), directory, ir_name);
        STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, ir_path, &error), KOVA_LLVM_BRIDGE_OK);
        CHECK(file_contains(ir_path, must_contain_ir, strlen(must_contain_ir)));
        CHECK(remove(ir_path) == 0);
    } else if (expected_status != KOVA_LLVM_BRIDGE_OK && must_contain_err != NULL) {
        CHECK(strstr(error.message, must_contain_err) != NULL);
    }
    kova_llvm_bridge_cgu_destroy(cgu);
    free(blob);
}

static void test_pir_const_strtab_bounds(const char *directory)
{
    pir_const_fixture norm;
    pir_const_fixture empty;
    pir_init_const_fixture(&norm, 0);
    pir_init_const_fixture(&empty, 1);

    const uint32_t slen = norm.b.strtab_len;

    /* Valid empty strtab + empty text/bytes constants */
    pir_check_const_case(&empty, empty.t_str, 0, 0, KOVA_LLVM_BRIDGE_OK,
                         directory, "empty_str", NULL, NULL);
    pir_check_const_case(&empty, empty.t_bytes, 0, 0, KOVA_LLVM_BRIDGE_OK,
                         directory, "empty_bytes", NULL, NULL);

    /* Valid empty string at exact end of non-empty strtab */
    pir_check_const_case(&norm, norm.t_str, slen, 0, KOVA_LLVM_BRIDGE_OK,
                         directory, "end_empty", NULL, NULL);

    /* Valid ordinary text and bytes reaching exact end of strtab (no trailing NUL) */
    pir_check_const_case(&norm, norm.t_str, norm.tail_off, 4, KOVA_LLVM_BRIDGE_OK,
                         directory, "tail_str", "c\"tail\\00\"", NULL);
    pir_check_const_case(&norm, norm.t_bytes, norm.tail_off, 4, KOVA_LLVM_BRIDGE_OK,
                         directory, "tail_bytes", "c\"tail\\00\"", NULL);

    /* Valid NUL-terminated u8 / mut u8 pointer string constants */
    pir_check_const_case(&norm, norm.t_ptr_u8, norm.cstr_off, 4, KOVA_LLVM_BRIDGE_OK,
                         directory, "cstr_u8", "c\"cstr\\00\"", NULL);
    pir_check_const_case(&norm, norm.t_ptr_mut_u8, norm.cstr_off, 4, KOVA_LLVM_BRIDGE_OK,
                         directory, "cstr_mut_u8", "c\"cstr\\00\"", NULL);

    /* Valid integer, null pointer, and numeric pointer constants */
    pir_check_const_case(&norm, norm.t_i64, 42, 0, KOVA_LLVM_BRIDGE_OK,
                         directory, "int42", "ret i64 42", NULL);
    pir_check_const_case(&norm, norm.t_ptr_u8, 0, 0, KOVA_LLVM_BRIDGE_OK,
                         directory, "null_ptr", "ret ptr null", NULL);
    pir_check_const_case(&norm, norm.t_ptr_u8, 0x1000u, 0, KOVA_LLVM_BRIDGE_OK,
                         directory, "num_ptr", "inttoptr", NULL);

    /* Reject text/bytes out-of-bounds offset, wraparound offset, and out-of-bounds length */
    pir_check_const_case(&norm, norm.t_str, UINT64_MAX - 1u, 4, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&norm, norm.t_str, (uint64_t)slen + 1u, 0, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&norm, norm.t_str, (uint64_t)(slen - 2u), 3, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&norm, norm.t_str, 1, UINT32_MAX, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&norm, norm.t_bytes, UINT64_MAX - 1u, 4, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&norm, norm.t_bytes, slen, 1, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");

    /* Reject empty strtab with non-empty or non-zero offset constants */
    pir_check_const_case(&empty, empty.t_str, 0, 1, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&empty, empty.t_bytes, 1, 0, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&empty, empty.t_ptr_u8, 0, 1, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");

    /* Reject u8 / mut u8 pointer strings with wraparound, OOB, missing NUL room, or non-NUL */
    pir_check_const_case(&norm, norm.t_ptr_u8, UINT64_MAX - 1u, 4, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&norm, norm.t_ptr_u8, norm.tail_off, 4, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&norm, norm.t_ptr_u8, norm.tail_off, 2, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
    pir_check_const_case(&norm, norm.t_ptr_mut_u8, norm.cstr_off, UINT32_MAX, KOVA_LLVM_BRIDGE_INVALID_IR,
                         directory, NULL, NULL, "strtab");
}

/* Test 7: LLVM optimization attributes (noalias/noundef/willreturn/nounwind/readonly) + ASan/TSan */
static void test_pir_opt_attributes(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "opt_attrs");
    uint32_t t_i64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_ptr = cb_type(&b, 31 /*PTR*/, 0, 0, 8, cb_sym(&b, "ptr"), t_i64, TB_NONE, 0, 0);

    /* Big4 struct (32 bytes > 16B -> dps_sret eligible) */
    uint32_t sf = cb_field(&b, cb_sym(&b, "a"), t_i64, 8, 0);
    cb_field(&b, cb_sym(&b, "b"), t_i64, 8, 0);
    cb_field(&b, cb_sym(&b, "c"), t_i64, 8, 0);
    cb_field(&b, cb_sym(&b, "d"), t_i64, 8, 0);
    uint32_t t_big = cb_type(&b, 23 /*STRUCT*/, 2 /*STRUCT_C*/, 0, 8, cb_sym(&b, "Big4"),
                             TB_NONE, TB_NONE, sf, 4);

    /* Extern allocator keel_alloc_slab(i64) -> ptr */
    uint32_t pa = cb_field(&b, cb_sym(&b, "n"), t_i64, 8, 0);
    uint32_t fn_alloc = cb_func(&b, "keel_alloc_slab", "keel_alloc_slab", t_ptr, pa, 1,
                                (1u << 0) /*CBPIR_FN_EXTERN*/, TB_NONE);

    /* Extern pure query keel_str_len(ptr) -> i64 */
    uint32_t ps = cb_field(&b, cb_sym(&b, "s"), t_ptr, 8, 0);
    uint32_t fn_slen = cb_func(&b, "keel_str_len", "keel_str_len", t_i64, ps, 1,
                               (1u << 0) /*CBPIR_FN_EXTERN*/, TB_NONE);

    /* Kova dps_sret function make_big(i64) -> Big4 */
    uint32_t pm = cb_field(&b, cb_sym(&b, "x"), t_i64, 8, 0);
    uint32_t fn_make = cb_func(&b, "make_big", "kova_fn_make_big", t_big, pm, 1,
                               (1u << 19) /*CBPIR_FN_DPS_SRET*/, TB_NONE);

    /* Kova caller calling keel_alloc_slab, keel_str_len, NEW (keel_arena_alloc), and make_big */
    uint32_t pc = cb_field(&b, cb_sym(&b, "n"), t_i64, 8, 0);
    uint32_t fn_use = cb_func(&b, "use_attrs", "kova_fn_use_attrs", t_i64, pc, 1, 0, TB_NONE);

    /* Pod 0: make_big(x) -> Big4 { x, x, x, x } */
    uint32_t i0 = b.inst_count, b0 = b.block_count;
    cb_inst(&b, 2 /*PARAM*/, 0, 0, t_i64, 0, 0, 0, TB_NONE);
    uint32_t agg_e = cb_extra(&b, 0);
    cb_extra(&b, 0);
    cb_extra(&b, 0);
    cb_extra(&b, 0);
    cb_inst(&b, 15 /*AGGREGATE*/, 0, 1, t_big, agg_e, 4, 0, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);
    uint32_t st0 = cb_extra(&b, 2);
    cb_block(&b, st0, 1, 1);
    b.funcs[fn_make].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_make, b0, 1, i0, 3, 0, 0, 0, 0, TB_NONE, 0, 0};

    /* Pod 1: use_attrs(n) -> calls keel_alloc_slab(n), keel_str_len(p), NEW(n), make_big(n) */
    uint32_t i1 = b.inst_count, b1 = b.block_count;
    cb_inst(&b, 2 /*PARAM*/, 0, 0, t_i64, 0, 0, 0, TB_NONE);
    uint32_t ca0 = cb_extra(&b, 0);
    cb_inst(&b, 13 /*CALL*/, 0, 1, t_ptr, ca0, 1, fn_alloc, TB_NONE);
    uint32_t ca1 = cb_extra(&b, 1);
    cb_inst(&b, 13 /*CALL*/, 0, 2, t_i64, ca1, 1, fn_slen, TB_NONE);
    uint32_t new_e = cb_extra(&b, 1 /*XTAG_VALUE*/);
    cb_extra(&b, 0);
    cb_inst(&b, 86 /*NEW*/, 0, 3, t_ptr, new_e, 2, 0, TB_NONE);
    uint32_t ca2 = cb_extra(&b, 2);
    cb_inst(&b, 13 /*CALL*/, 0, 4, t_big, ca2, 1, fn_make, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 2, 0, 0, TB_NONE);
    uint32_t st1 = cb_extra(&b, 1);
    cb_extra(&b, 2);
    cb_extra(&b, 3);
    cb_extra(&b, 4);
    cb_extra(&b, 5);
    cb_block(&b, st1, 5, 1);
    b.funcs[fn_use].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_use, b1, 1, i1, 6, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);

    /* Inspect unoptimized lowered IR for exact optimization attributes */
    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_pir_options pir_opts = {
        2, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "opt_attrs.pir"
    };
    kova_llvm_bridge_cgu *cgu = create(&cgu_opts);
    char ir_path[4096], obj_path[4096];
    make_path(ir_path, sizeof(ir_path), directory, "pir_opt_attrs.ll");
    STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, ir_path, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(file_contains(ir_path, "declare noalias ptr @keel_alloc_slab(i64 noundef)",
                        strlen("declare noalias ptr @keel_alloc_slab(i64 noundef)")));
    CHECK(file_contains(ir_path, "declare noalias ptr @keel_arena_alloc(ptr, i64 noundef)",
                        strlen("declare noalias ptr @keel_arena_alloc(ptr, i64 noundef)")));
    CHECK(file_contains(ir_path, "declare noundef i64 @keel_str_len(ptr)",
                        strlen("declare noundef i64 @keel_str_len(ptr)")));
    CHECK(file_contains(ir_path, "memory(read)", strlen("memory(read)")));
    CHECK(file_contains(ir_path, "willreturn", strlen("willreturn")));
    CHECK(file_contains(ir_path, "ptr noalias noundef nonnull writeonly sret(%struct.Big4) align 8",
                        strlen("ptr noalias noundef nonnull writeonly sret(%struct.Big4) align 8")));
    CHECK(file_contains(ir_path, "define noundef i64 @kova_fn_use_attrs(i64 noundef",
                        strlen("define noundef i64 @kova_fn_use_attrs(i64 noundef")));
    CHECK(remove(ir_path) == 0);
    kova_llvm_bridge_cgu_destroy(cgu);

    /* Verify O2, ASan, and TSan all optimize & emit object cleanly */
    const uint32_t sans[3] = {
        KOVA_LLVM_BRIDGE_SANITIZER_NONE,
        KOVA_LLVM_BRIDGE_SANITIZER_ADDRESS,
        KOVA_LLVM_BRIDGE_SANITIZER_THREAD
    };
    for (int s = 0; s < 3; ++s) {
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_OK);
        STATUS(kova_llvm_bridge_cgu_optimize_sanitized(cgu, 2, sans[s], &error), KOVA_LLVM_BRIDGE_OK);
        snprintf(obj_path, sizeof(obj_path), "%s/pir_opt_attrs_s%d.o", directory, s);
        STATUS(kova_llvm_bridge_cgu_emit_object(cgu, obj_path, NULL, &error), KOVA_LLVM_BRIDGE_OK);
        CHECK(remove(obj_path) == 0);
        kova_llvm_bridge_cgu_destroy(cgu);
    }
    free(blob);
}


static void test_pir_fmt_unit_enum(const char *directory)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, "fmt_unit_enum");
    uint32_t t_str = cb_type(&b, 18 /*STRING*/, 0, 0, 8, cb_sym(&b, "String"), TB_NONE, TB_NONE, 0, 0);
    uint32_t v0 = cb_variant(&b, cb_sym(&b, "NotFound"), 0, 0, 0);
    cb_variant(&b, cb_sym(&b, "Denied"), 0, 0, 1);
    uint32_t t_err = cb_type(&b, 24 /*ENUM*/, 0, 8, 1, cb_sym(&b, "MyErr"), TB_NONE, TB_NONE, v0, 2);

    uint32_t c_pre = cb_const_str(&b, "err=", t_str);
    uint32_t c_post = cb_const_str(&b, "", t_str);
    uint32_t s_spec = cb_sym(&b, "-");

    uint32_t pe = cb_field(&b, cb_sym(&b, "e"), t_err, 1, 0);
    uint32_t fn_fmt = cb_func(&b, "fmt_err", "keel_fn_fmt_err", t_str, pe, 1, 0, TB_NONE);

    uint32_t i0 = b.inst_count, b0 = b.block_count;
    cb_inst(&b, 2 /*PARAM*/, 0, 0, t_err, 0, 0, 0, TB_NONE);
    uint32_t fe = cb_extra(&b, 5 /*XTAG_CONST*/);
    cb_extra(&b, c_pre);
    cb_extra(&b, 4 /*XTAG_SYM*/);
    cb_extra(&b, s_spec);
    cb_extra(&b, 1 /*XTAG_VALUE*/);
    cb_extra(&b, 0);
    cb_extra(&b, 5 /*XTAG_CONST*/);
    cb_extra(&b, c_post);
    cb_inst(&b, 102 /*FMT_SPEC*/, 0, 1, t_str, fe, 8, 0, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 1, 0, 0, TB_NONE);
    uint32_t st0 = cb_extra(&b, 1);
    cb_extra(&b, 2);
    cb_block(&b, st0, 2, 1);
    b.funcs[fn_fmt].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_fmt, b0, 1, i0, 3, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);

    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_pir_options pir_opts = {
        2, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "fmt_unit_enum.pir"
    };
    kova_llvm_bridge_cgu *cgu = create(&cgu_opts);
    char ir_path[4096];
    make_path(ir_path, sizeof(ir_path), directory, "pir_fmt_unit_enum.ll");
    STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, ir_path, &error), KOVA_LLVM_BRIDGE_OK);
    CHECK(file_contains(ir_path, "NotFound", strlen("NotFound")));
    CHECK(file_contains(ir_path, "Denied", strlen("Denied")));
    CHECK(file_contains(ir_path, "switch i", strlen("switch i")));
    CHECK(!file_contains(ir_path, "sext %enum.", strlen("sext %enum.")));
    kova_llvm_bridge_cgu_destroy(cgu);
    free(blob);
}

static void run_pir_simd_case(const char *directory, const char *name, uint16_t load_flags)
{
    cbpir_builder b;
    cb_init(&b);
    uint32_t pkg = cb_sym(&b, name);
    uint32_t t_i64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_u8 = cb_type(&b, 8 /*U8*/, 0, 0, 1, cb_sym(&b, "u8"), TB_NONE, TB_NONE, 0, 0);
    uint32_t t_slice = cb_type(&b, 29 /*SLICE*/, 0, 0, 8, cb_sym(&b, "slice_u8"), t_u8, TB_NONE, 0, 0);
    uint32_t c_16 = cb_const_int(&b, 16, t_i64);
    uint32_t t_vec16 = cb_type(&b, 28 /*ARRAY*/, 0, 0, 1, cb_sym(&b, "vec16_u8"), t_u8, c_16, 0, 0);
    uint32_t c_quote = cb_const_int(&b, 34, t_u8);

    uint32_t p0 = cb_field(&b, cb_sym(&b, "buf"), t_slice, 8, 0);
    cb_field(&b, cb_sym(&b, "pos"), t_i64, 8, 0);
    uint32_t fn_id = cb_func(&b, name, name, t_i64, p0, 2, 0, TB_NONE);

    uint32_t i0 = b.inst_count, b0 = b.block_count;
    cb_inst(&b, 2 /*PARAM*/, 0, 0, t_slice, 0, 0, 0, TB_NONE);
    cb_inst(&b, 2 /*PARAM*/, 0, 1, t_i64, 1, 0, 0, TB_NONE);
    uint32_t load_e = cb_extra(&b, 1 /*XTAG_VALUE*/);
    cb_extra(&b, 0);
    cb_extra(&b, 1 /*XTAG_VALUE*/);
    cb_extra(&b, 1);
    cb_inst(&b, 117 /*SIMD*/, load_flags, 2, t_vec16, load_e, 4, 2 /*SIMD_LOAD*/, TB_NONE);
    cb_inst(&b, 3 /*CONST*/, 0, 3, t_u8, c_quote, 0, 0, TB_NONE);
    uint32_t splat_e = cb_extra(&b, 1 /*XTAG_VALUE*/);
    cb_extra(&b, 3);
    cb_inst(&b, 117 /*SIMD*/, 0, 4, t_vec16, splat_e, 2, 1 /*SIMD_SPLAT*/, TB_NONE);
    uint32_t eq_e = cb_extra(&b, 1 /*XTAG_VALUE*/);
    cb_extra(&b, 2);
    cb_extra(&b, 1 /*XTAG_VALUE*/);
    cb_extra(&b, 4);
    cb_inst(&b, 117 /*SIMD*/, 0, 5, t_i64, eq_e, 4, 21 /*SIMD_EQ_MASK*/, TB_NONE);
    cb_inst(&b, 20 /*RETURN*/, 0, TB_NONE, TB_NONE, 5, 0, 0, TB_NONE);
    uint32_t st0 = cb_extra(&b, 2);
    cb_extra(&b, 3);
    cb_extra(&b, 4);
    cb_extra(&b, 5);
    cb_extra(&b, 6);
    cb_block(&b, st0, 5, 1);
    b.funcs[fn_id].pod_index = b.pod_count;
    b.pods[b.pod_count++] = (test_cbpir_pod){fn_id, b0, 1, i0, 7, 0, 0, 0, 0, TB_NONE, 0, 0};

    size_t sz = 0;
    uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);

    kova_llvm_bridge_cgu_options cgu_opts = native_options();
    kova_llvm_bridge_pir_options pir_opts = {
        2, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "simd_case.pir"
    };
    kova_llvm_bridge_cgu *cgu = create(&cgu_opts);
    char ir_path[4096], fname[128];
    snprintf(fname, sizeof(fname), "pir_%s.ll", name);
    make_path(ir_path, sizeof(ir_path), directory, fname);
    STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_OK);
    STATUS(kova_llvm_bridge_cgu_emit_ir(cgu, ir_path, &error), KOVA_LLVM_BRIDGE_OK);
    /* Whole-value alloca bitcast replaces 16x per-lane extractvalue/insertelement scalarization */
    CHECK(file_contains(ir_path, "simd.v2a", strlen("simd.v2a")));
    CHECK(file_contains(ir_path, "simd.a2v", strlen("simd.a2v")));
    CHECK(!file_contains(ir_path, "extractvalue [16 x i8]", strlen("extractvalue [16 x i8]")));
    /* CBPIR_FLAG_INBOUNDS skips the 3 SIMD slice bounds checks */
    if ((load_flags & (1u << 10)) != 0u) {
        CHECK(!file_contains(ir_path, "slice index out of bounds", strlen("slice index out of bounds")));
    } else {
        CHECK(file_contains(ir_path, "slice index out of bounds", strlen("slice index out of bounds")));
    }
    kova_llvm_bridge_cgu_destroy(cgu);
    free(blob);
}

static void test_pir_simd_alloca_cast_and_inbounds(const char *directory)
{
    run_pir_simd_case(directory, "simd_checked", 0);
    run_pir_simd_case(directory, "simd_inbounds", (uint16_t)(1u << 10));
}

static void test_pir_layout_trust_boundary(int has_wasm)
{
    const kova_llvm_bridge_cgu_options cgu_opts = native_options();
    const kova_llvm_bridge_pir_options pir_opts = {
        0, 0, KOVA_LLVM_BRIDGE_SANITIZER_NONE, 0, NULL, "u2_trust.pir"
    };
    kova_llvm_bridge_cgu *cgu = NULL;

    /* Helper macro to locate ptr64 table and footer in serialized blob */
#define TB_FIND_LAYOUT(BLOB, DIRS, EXT, BODY_END, FOOT, START64, T64, F64) \
    const test_cbpir_dir *(DIRS) = (const test_cbpir_dir *)((BLOB) + 64); \
    uint32_t *(EXT) = (uint32_t *)((BLOB) + (DIRS)[10].offset); \
    const uint64_t (BODY_END) = (DIRS)[10].count - 8u; \
    uint32_t *(FOOT) = (EXT) + (BODY_END); \
    const uint32_t (START64) = (FOOT)[5]; \
    tb_ty_layout *(T64) = (tb_ty_layout *)((EXT) + (START64)); \
    tb_fld_layout *(F64) = (tb_fld_layout *)((EXT) + (START64) + (DIRS)[2].count * 6u);

    /* 1. P0 #1: Forged primitive size (i64 declared as size=1, align=1) -> rejected */
    {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "forged_prim");
        uint32_t ti64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        TB_FIND_LAYOUT(blob, dirs, ext, body_end, foot, s64, t64, f64);
        (void)f64; (void)s64; (void)body_end;
        t64[ti64].size = 1u;
        t64[ti64].align = 1u;
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "DataLayout mismatch") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

    /* 2. P0 #2: Forged enum payload capacity (0 for i64 payload) -> rejected */
    {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "forged_enum");
        uint32_t ti64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
        uint32_t p0 = cb_field(&b, cb_sym(&b, "v"), ti64, 8, 0);
        uint32_t v0 = cb_variant(&b, cb_sym(&b, "Big"), p0, 1, 0);
        uint32_t tenum = cb_type(&b, 24 /*ENUM*/, 0, 32, 4, cb_sym(&b, "E"), TB_NONE, TB_NONE, v0, 1);
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        TB_FIND_LAYOUT(blob, dirs, ext, body_end, foot, s64, t64, f64);
        (void)f64; (void)s64; (void)body_end;
        t64[tenum].p0 = 0u;
        t64[tenum].size = 4u;
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "enum layout payload capacity") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

    /* 3. P0 #2: Forged error-union payload capacity (0 for i64 member) -> rejected */
    {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "forged_eu");
        uint32_t ti64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
        uint32_t m0 = cb_extra(&b, ti64);
        uint32_t teu = cb_type(&b, 27 /*ERRUNION*/, 0, 0, 4, cb_sym(&b, "ErrU"), TB_NONE, TB_NONE, m0, 1);
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        TB_FIND_LAYOUT(blob, dirs, ext, body_end, foot, s64, t64, f64);
        (void)f64; (void)s64; (void)body_end;
        t64[teu].p0 = 0u;
        t64[teu].size = 4u;
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "errunion layout payload capacity") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

    /* 4. P0 #3: Forged CBPIR_FLF_TRAP_MESSAGE on ordinary String field -> rejected */
    {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "forged_trap_msg");
        uint32_t tstr = cb_type(&b, 18 /*STRING*/, 0, 0, 8, cb_sym(&b, "String"), TB_NONE, TB_NONE, 0, 0);
        uint32_t f0 = cb_field(&b, cb_sym(&b, "msg"), tstr, 8, 0);
        uint32_t ts = cb_type(&b, 23 /*STRUCT*/, 0, 0, 8, cb_sym(&b, "Ordinary"), TB_NONE, TB_NONE, f0, 1);
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        TB_FIND_LAYOUT(blob, dirs, ext, body_end, foot, s64, t64, f64);
        (void)s64; (void)body_end;
        f64[t64[ts].p0].flags |= (1u << 1) /*CBPIR_FLF_TRAP_MESSAGE*/;
        f64[t64[ts].p0].size = 8u;
        t64[ts].size = 8u;
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "TRAP_MESSAGE") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

    /* 5. P0 #3: Forged CBPIR_FLF_OMITTED_ZST on non-ZST field -> rejected */
    {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "forged_zst");
        uint32_t ti64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
        uint32_t f0 = cb_field(&b, cb_sym(&b, "x"), ti64, 8, 0);
        uint32_t ts = cb_type(&b, 23 /*STRUCT*/, 4u /*TRANSPARENT*/, 0, 8, cb_sym(&b, "Wrap"), TB_NONE, TB_NONE, f0, 1);
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        TB_FIND_LAYOUT(blob, dirs, ext, body_end, foot, s64, t64, f64);
        (void)s64; (void)body_end;
        f64[t64[ts].p0].flags |= 1u /*CBPIR_FLF_OMITTED_ZST*/;
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "OMITTED_ZST") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

    /* 6. P1 #4: Swapped field order on @repr(.c) struct with two equal-sized i32 fields -> rejected */
    {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "swapped_c");
        uint32_t ti32 = cb_type(&b, 5 /*I32*/, 0, 0, 4, cb_sym(&b, "i32"), TB_NONE, TB_NONE, 0, 0);
        uint32_t f0 = cb_field(&b, cb_sym(&b, "a"), ti32, 4, 0);
        cb_field(&b, cb_sym(&b, "b"), ti32, 4, 0);
        uint32_t ts = cb_type(&b, 23 /*STRUCT*/, 2u /*STRUCT_C*/, 0, 4, cb_sym(&b, "PairC"), TB_NONE, TB_NONE, f0, 2);
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        TB_FIND_LAYOUT(blob, dirs, ext, body_end, foot, s64, t64, f64);
        (void)s64; (void)body_end;
        /* Swap decl_index while keeping aggregate size/align identical (8/4) */
        f64[t64[ts].p0 + 0].decl_index = 1u;
        f64[t64[ts].p0 + 1].decl_index = 0u;
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "fixed-order struct field order violation") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

    /* 7. P1 #5: Non-contiguous gap between ptr64 and ptr32 tables -> rejected */
    {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "gap_trailer");
        cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        /* Build a new blob with 1 extra padding word inserted between table64 and table32 */
        const test_cbpir_dir *dirs = (const test_cbpir_dir *)(blob + 64);
        const uint32_t *orig_ext = (const uint32_t *)(blob + dirs[10].offset);
        const uint64_t orig_cnt = dirs[10].count;
        const uint32_t *orig_foot = orig_ext + (orig_cnt - 8u);
        const uint32_t s32 = orig_foot[6];
        const uint64_t new_cnt = orig_cnt + 1u;
        const uint64_t new_sec_bytes = (new_cnt * 4u + 7u) & ~(uint64_t)7u;
        const uint64_t old_sec_bytes = (orig_cnt * 4u + 7u) & ~(uint64_t)7u;
        const int64_t delta = (int64_t)new_sec_bytes - (int64_t)old_sec_bytes;
        const size_t new_sz = (size_t)((int64_t)sz + delta);
        uint8_t *gapped = calloc(1, new_sz);
        CHECK(gapped != NULL);
        memcpy(gapped, blob, (size_t)dirs[10].offset);
        test_cbpir_header *nhdr = (test_cbpir_header *)gapped;
        nhdr->total_size = new_sz;
        test_cbpir_dir *ndirs = (test_cbpir_dir *)(gapped + 64);
        ndirs[10].count = new_cnt;
        for (int s = 11; s < 14; ++s) ndirs[s].offset = (uint64_t)((int64_t)ndirs[s].offset + delta);
        uint32_t *next = (uint32_t *)(gapped + ndirs[10].offset);
        memcpy(next, orig_ext, (size_t)s32 * 4u);
        next[s32] = 0u; /* gap word */
        memcpy(next + s32 + 1u, orig_ext + s32, (size_t)(orig_cnt - s32) * 4u);
        next[new_cnt - 2u] = s32 + 1u; /* advance start32 past the gap */
        for (int s = 11; s < 14; ++s) {
            if (dirs[s].count > 0) {
                memcpy(gapped + ndirs[s].offset, blob + dirs[s].offset, (size_t)(dirs[s].count * dirs[s].stride));
            }
        }
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, gapped, new_sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "non-contiguous type layout tables") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(gapped);
        free(blob);
    }

    /* 8. P1 #6: Block operand list referencing into [start64..phys_len) trailer words -> rejected */
    {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "trailer_operand");
        uint32_t ti64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
        uint32_t blk = cb_block(&b, 0, 1, 0);
        uint32_t fn = cb_func(&b, "f", "f", ti64, 0, 0, 0, TB_NONE);
        b.pods[b.pod_count++] = (test_cbpir_pod){fn, blk, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0};
        b.funcs[fn].pod_index = 0;
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        TB_FIND_LAYOUT(blob, dirs, ext, body_end, foot, s64, t64, f64);
        (void)ext; (void)body_end; (void)foot; (void)t64; (void)f64;
        test_cbpir_block *blks = (test_cbpir_block *)(blob + dirs[8].offset);
        blks[0].insts_start = s64;
        blks[0].insts_len = 1u;
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "block inst list out of bounds") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

    /* 9. P1 #9: Unnamed recursive array cycle -> rejected cleanly without stack overflow */
    {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "arr_cycle");
        uint32_t ti64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
        uint32_t c2 = cb_const_int(&b, 2, ti64);
        uint32_t tarr = cb_type(&b, 28 /*ARRAY*/, 0, 0, 8, TB_NONE, ti64, c2, 0, 0);
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        const test_cbpir_dir *dirs = (const test_cbpir_dir *)(blob + 64);
        test_cbpir_type *tys = (test_cbpir_type *)(blob + dirs[2].offset);
        tys[tarr].first = tarr; /* self-referential unnamed array cycle */
        cgu = create(&cgu_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_INVALID_IR);
        CHECK(strstr(error.message, "cyclic by-value type detected") != NULL);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

    /* 10. wasm32 / ptr32 layout verification across ptr, isize, String, Slice, ErrUnion, Struct */
    if (has_wasm) {
        cbpir_builder b;
        cb_init(&b);
        uint32_t pkg = cb_sym(&b, "wasm32_layout");
        uint32_t tvoid = cb_type(&b, 1 /*VOID*/, 0, 0, 1, cb_sym(&b, "void"), TB_NONE, TB_NONE, 0, 0);
        uint32_t ti64 = cb_type(&b, 6 /*I64*/, 0, 0, 8, cb_sym(&b, "i64"), TB_NONE, TB_NONE, 0, 0);
        uint32_t tisize = cb_type(&b, 13 /*ISIZE*/, 0, 0, 8, cb_sym(&b, "isize"), TB_NONE, TB_NONE, 0, 0);
        uint32_t tptr = cb_type(&b, 31 /*PTR*/, 0, 0, 8, cb_sym(&b, "ptr"), ti64, TB_NONE, 0, 0);
        uint32_t tstr = cb_type(&b, 18 /*STRING*/, 0, 0, 8, cb_sym(&b, "String"), TB_NONE, TB_NONE, 0, 0);
        uint32_t tsl = cb_type(&b, 29 /*SLICE*/, 0, 0, 8, cb_sym(&b, "slice"), ti64, TB_NONE, 0, 0);
        uint32_t m0 = cb_extra(&b, ti64);
        uint32_t teu = cb_type(&b, 27 /*ERRUNION*/, 0, 0, 4, cb_sym(&b, "ErrU"), TB_NONE, TB_NONE, m0, 1);
        uint32_t f0 = cb_field(&b, cb_sym(&b, "p"), tptr, 0, 0);
        cb_field(&b, cb_sym(&b, "n"), tisize, 0, 0);
        cb_field(&b, cb_sym(&b, "v"), ti64, 0, 0);
        cb_field(&b, cb_sym(&b, "s"), tstr, 0, 0);
        cb_field(&b, cb_sym(&b, "sl"), tsl, 0, 0);
        cb_field(&b, cb_sym(&b, "e"), teu, 0, 0);
        cb_type(&b, 23 /*STRUCT*/, 2u /*STRUCT_C*/, 0, 0, cb_sym(&b, "WasmAgg"), TB_NONE, TB_NONE, f0, 6);
        cb_func(&b, "noop", "noop", tvoid, 0, 0, 0, TB_NONE);
        size_t sz = 0;
        uint8_t *blob = cb_serialize(&b, 0, pkg, TB_NONE, &sz);
        const kova_llvm_bridge_cgu_options w32_opts = {
            {KOVA_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"}, 0, 1, NULL
        };
        cgu = create(&w32_opts);
        STATUS(test_lower_pir(cgu, blob, sz, &pir_opts, &error), KOVA_LLVM_BRIDGE_OK);
        kova_llvm_bridge_cgu_destroy(cgu);
        free(blob);
    }

#undef TB_FIND_LAYOUT
}

int main(int argc, char **argv)
{
    const kova_llvm_bridge_target split_targets[] = {
#if defined(__aarch64__) || defined(_M_ARM64)
        {KOVA_LLVM_BRIDGE_NATIVE, "aarch64-unknown-linux-gnu"},
        {KOVA_LLVM_BRIDGE_NATIVE, "aarch64-pc-windows-msvc"},
#else
        {KOVA_LLVM_BRIDGE_NATIVE, "x86_64-unknown-linux-gnu"},
        {KOVA_LLVM_BRIDGE_NATIVE, "x86_64-pc-windows-msvc"},
#endif
        {KOVA_LLVM_BRIDGE_WASM32, "wasm32-unknown-unknown"},
        {KOVA_LLVM_BRIDGE_WASM64, "wasm64-unknown-unknown"},
    };
    size_t i;

    if (argc == 3 && strcmp(argv[1], "__internal_llvm_worker") == 0)
        return (int)kova_llvm_bridge_worker_entry(argv[2]);

    if (argc == 3 && strcmp(argv[1], "--emit-worker-object") == 0) {
        const kova_llvm_bridge_cgu_options options = native_options();
        kova_llvm_bridge_cgu *cgu = create(&options);
        load_plain(cgu);
        STATUS(kova_llvm_bridge_cgu_emit_object(cgu, argv[2], NULL, &error), KOVA_LLVM_BRIDGE_OK);
        kova_llvm_bridge_cgu_destroy(cgu);
        return 0;
    }

    CHECK(argc >= 1 && argc <= 3);
    const char *directory = argc >= 2 ? argv[1] : KEEL_ABI_TEST_DIR;
    char profile[16384];
    CHECK(kova_llvm_bridge_host_cpu_profile(profile, sizeof(profile)) == KOVA_LLVM_BRIDGE_OK);
    char *separator = strchr(profile, ':');
    CHECK(separator && separator != profile);
    char *prior = NULL;
    for (char *flag = strtok(separator + 1, ","); flag; flag = strtok(NULL, ",")) {
        CHECK((*flag == '+' || *flag == '-') && (!prior || strcmp(prior, flag) < 0));
        prior = flag;
    }
    CHECK(kova_llvm_bridge_host_cpu_profile(profile, 1) != KOVA_LLVM_BRIDGE_OK);
    const kova_llvm_bridge_cgu_options wasm64 = {split_targets[3], 0, 1, NULL};
    kova_llvm_bridge_cgu *fixture = NULL;
    const kova_llvm_bridge_status wasm_status = kova_llvm_bridge_cgu_create(&wasm64, &fixture, &error);
    const int has_wasm = wasm_status != KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET;
    char wasm64_bitcode[4096];
    if (has_wasm) {
        check_status(wasm_status, KOVA_LLVM_BRIDGE_OK, __LINE__);
        load_plain(fixture);
        make_path(wasm64_bitcode, sizeof(wasm64_bitcode), directory, "wasm64 input.bc");
        STATUS(kova_llvm_bridge_cgu_emit_bitcode(fixture, wasm64_bitcode, 0, &error), KOVA_LLVM_BRIDGE_OK);
        kova_llvm_bridge_cgu_destroy(fixture);
    }
#if defined(__x86_64__) || defined(_M_X64)
    phase("test_x86_target");
    test_x86_target();
#endif
    phase("test_coroutine_passes");
    test_coroutine_passes();
    phase("test_lifecycle");
    test_lifecycle(directory, has_wasm);
    if (has_wasm) {
        phase("test_fatal_emission");
        test_fatal_emission(directory);
        phase("test_fatal_link");
        test_fatal_link(directory, wasm64_bitcode);
    }
    phase("test_native");
    test_native(directory, argc == 3 ? argv[2] : KEEL_ABI_TEST_SDK);
    phase("test_coff_o0_dead_code");
    test_coff_o0_dead_code(directory, split_targets[1]);
    const size_t split_count = has_wasm ? sizeof(split_targets) / sizeof(split_targets[0]) : 2;
    for (i = 0; i < split_count; ++i) {
        phase("test_split_dwarf");
        test_split_dwarf(directory, split_targets[i]);
    }
    if (has_wasm) {
        phase("test_wasm32");
        test_wasm(directory, KOVA_LLVM_BRIDGE_WASM32, wasm64_bitcode);
        phase("test_wasm64");
        test_wasm(directory, KOVA_LLVM_BRIDGE_WASM64, wasm64_bitcode);
        CHECK(remove(wasm64_bitcode) == 0);
    }
#ifndef _WIN32
    phase("test_small_caller_stack_o3_stress");
    test_small_caller_stack_o3_stress(directory);
    if (has_wasm) {
        phase("test_worker_self_exec");
        test_worker_self_exec(directory);
    }
#endif
    phase("test_foreign_targets_and_layout_queries");
    test_foreign_targets_and_layout_queries();
    phase("test_link_validation");
    test_link_validation();
    phase("test_pir_wire_sizes");
    test_pir_wire_sizes();
    phase("test_pir_unit_aggregate");
    test_pir_unit_aggregate(directory);
    phase("test_pir_unit_aggregate_void_call");
    test_pir_unit_aggregate_void_call(directory);
    phase("test_pir_arith_ctrl_main");
    test_pir_arith_ctrl_main(directory);
    phase("test_pir_structs_sret_closures");
    test_pir_structs_sret_closures(directory);
    phase("test_pir_seed_tuple_order");
    test_pir_seed_tuple_order(directory);
    phase("test_pir_transparent_markers");
    test_pir_transparent_markers(directory);
    phase("test_pir_poly_tls_atomics");
    test_pir_poly_tls_atomics(directory);
    phase("test_pir_sharding_and_threads");
    test_pir_sharding_and_threads(directory);
    phase("test_pir_coff_comdat_linkage");
    test_pir_coff_comdat_linkage(directory);
    phase("test_pir_dwarf_and_stackless");
    test_pir_dwarf_and_stackless(directory);
    phase("test_pir_malformed_rejection");
    test_pir_malformed_rejection();
    phase("test_pir_const_strtab_bounds");
    test_pir_const_strtab_bounds(directory);
    phase("test_pir_opt_attributes");
    test_pir_opt_attributes(directory);
    phase("test_pir_fmt_unit_enum");
    test_pir_fmt_unit_enum(directory);
    phase("test_pir_simd_alloca_cast_and_inbounds");
    test_pir_simd_alloca_cast_and_inbounds(directory);
    phase("test_pir_layout_trust_boundary");
    test_pir_layout_trust_boundary(has_wasm);
    return 0;
}
