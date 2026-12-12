"""KOV-1491 end-to-end compiler integration."""

import os
import platform
import shlex
import shutil

from test_direct_x86_64_pir_diff import CompilerTest, ROOT


HOTPATCH_DRIVER = r"""
#include "keel/runtime/rt_hotpatch.h"
#include <stdio.h>
#include <stdlib.h>
#include <sys/wait.h>
#include <unistd.h>

extern long call_b(long);
extern _Atomic(uintptr_t) kova_direct_hotpatch_slot;

static int executable_page_is_rx(uintptr_t address) {
    FILE *maps = fopen("/proc/self/maps", "r");
    if (!maps) return 0;
    char line[512], permissions[5];
    unsigned long begin, end;
    int result = 0;
    while (fgets(line, sizeof(line), maps)) {
        if (sscanf(line, "%lx-%lx %4s", &begin, &end, permissions) == 3 &&
            begin <= address && address < end) {
            result = permissions[0] == 'r' && permissions[1] == '-' && permissions[2] == 'x';
            break;
        }
    }
    fclose(maps);
    return result;
}

int main(int argc, char **argv) {
    static keel_dev_ctx_t ctx;
    const uint32_t slot = 3;
    const char *socket = "direct-hotpatch.sock";
    if (argc != 2 || call_b(7) != 17 || keel_hp_init(&ctx, socket)) return 1;

    /* Execute and poll on the same thread, so slab reclamation is quiescent. */
    atomic_store(&kova_direct_hotpatch_slot, (uintptr_t)&ctx.fn_slots[slot]);
    pid_t child = fork();
    if (child < 0) return 2;
    if (child == 0) {
        char error[512] = {0};
        uint64_t entry = 0, epoch = 0;
        int rc = keel_rt_hotpatch_object_uds(argv[1], socket, "patch_b$hotpatch_body",
                                            slot, 0, &entry, &epoch, error, sizeof(error));
        if (rc) fprintf(stderr, "UDS patch failed (%d) %s\n", rc, error);
        _exit(rc || !entry || epoch != 1);
    }
    int status = 0;
    for (int i = 0; i < 100; ++i) {
        keel_hp_poll_once(&ctx, 100);
        if (waitpid(child, &status, WNOHANG) == child) break;
        if (i == 99) return 3;
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status)) return 4;
    uintptr_t entry = keel_hp_slot_entry(&ctx, slot);
    if (atomic_load(&ctx.epoch) != 1 || !entry || !executable_page_is_rx(entry)) return 5;
    if (call_b(7) != 37) return 6;

    atomic_store(&kova_direct_hotpatch_slot, 0);
    keel_hp_shutdown(&ctx, socket);
    if (call_b(7) != 17) return 7;
    puts("A -> B updated through fn_slots on an RX slab");
    return 0;
}
"""


class KpirHotpatchInvalidation(CompilerTest):
    def test_direct_stable_entry_dispatches_through_live_uds_slot(self):
        native = platform.system() == "Linux" and platform.machine().lower() in ("x86_64", "amd64")
        image = os.environ.get("KOVA_HOTPATCH_LINUX_IMAGE")
        if not native and not image:
            self.skipTest("requires Linux x86_64 or KOVA_HOTPATCH_LINUX_IMAGE")

        directory = self.directory
        compiler_env = dict(self.env, KEEL_HOTPATCH_SYMBOL="patch_b", KEEL_FRONTEND_CACHE="0")
        source = directory / "direct_hotpatch.kova"
        for value, name in ((10, "initial.o"), (30, "patch.o")):
            source.write_text(f"""@export("patch_b")
pub fn b(value: i64) -> i64 {{ return value + {value} }}

@export("call_b")
pub fn a(value: i64) -> i64 {{ return b(value) }}
""", encoding="utf-8")
            self.command(
                self.compiler, "build", source, "--emit-obj", "--backend=direct-strict",
                "--target=x86_64-unknown-linux-gnu", "--hotpatch", "-o", directory / name,
                env=compiler_env,
            )

        (directory / "driver.c").write_text(HOTPATCH_DRIVER, encoding="utf-8")
        runtime = ROOT / "runtime"
        if native:
            cc = shlex.split(os.environ.get("CC", shutil.which("cc") or "cc"))
            self.command(
                *cc, "-std=c11", "-I", runtime / "abi/include", directory / "driver.c",
                directory / "initial.o", runtime / "native/rt_hotpatch.c", "-o", directory / "driver",
            )
            trace = self.command(directory / "driver", "patch.o", read=True)
        else:
            trace = self.command(
                "docker", "run", "--rm", "--pull=never", "--platform=linux/amd64",
                "-v", f"{directory}:/work", "-v", f"{runtime}:/runtime:ro", "-w", "/work", image,
                "sh", "-ec",
                "cc -std=c11 -I/runtime/abi/include driver.c initial.o "
                "/runtime/native/rt_hotpatch.c -o driver && ./driver patch.o",
                read=True,
            )
        self.assertIn("A -> B updated through fn_slots on an RX slab", trace)
