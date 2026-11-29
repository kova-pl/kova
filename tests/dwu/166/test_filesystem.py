import unittest
from unittest.mock import patch

from support import grant, host
from p2_host.core import Case, Trap, err, ok
from p2_host.filesystem import Preopen, Root


READ = [{"actions": ["read"], "paths": ["/cap/**"]}]
WRITE = [{"actions": ["write"], "paths": ["/cap/**"]}]
DENY = {
    "id": "secret", "domain": "fs", "actions": ["read", "write"],
    "paths": ["/cap/secret/**"], "reason": {"code": "explicit_denial", "message": "private"},
}


class FilesystemTests(unittest.TestCase):
    def test_preopen_confinement_and_directory_snapshots(self):
        tree = Root({"nested/data": b"hello", "secret/key": b"secret", "empty": None})
        with host(preopens=[Preopen("/cap", tree), Preopen("/other", Root())],
                  grant=grant({"fs": READ + WRITE}, [DENY])) as vm:
            [(root, name)] = vm.fs.directories()
            self.assertEqual(name, "/cap")
            self.assertEqual(vm.fs.get_flags(root), ok({"read"}))
            self.assertEqual(vm.fs.get_type(root), ok("directory"))
            for path in ("/cap/nested/data", "../other", "nested/../secret", "//nested/data"):
                self.assertEqual(vm.fs.open_at(root, set(), path, set(), {"read"}), err("not-permitted"))
            for path in ("", "nested\\data", "nul\0", "*"):
                self.assertEqual(vm.fs.open_at(root, set(), path, set(), {"read"}), err("invalid"))
            self.assertEqual(vm.fs.open_at(root, {"symlink-follow"}, "secret/key", set(), {"read"}), err("access"))
            self.assertEqual(vm.fs.open_at(root, set(), "nested/data", set(), {"write"}), err("read-only"))
            directory = vm.fs.open_at(root, set(), "./nested//", {"directory"}, {"read"}).value
            self.assertEqual(vm.fs.open_at(directory, set(), "../empty", set(), {"read"}), err("not-permitted"))
            self.assertEqual(vm.fs.open_at(directory, set(), "data/missing", set(), {"read"}), err("not-directory"))
            file = vm.fs.open_at(directory, set(), "data", set(), {"read"}).value
            same_file = vm.fs.open_at(root, set(), "nested/data", set(), {"read"}).value
            self.assertTrue(vm.fs.is_same_object(file, same_file))
            self.assertEqual(vm.fs.read(file, 1, 2), ok((b"el", False)))
            self.assertEqual(vm.fs.read(file, 5, 1), ok((b"", True)))
            self.assertEqual(vm.fs.write(file, 0, b"x"), err("bad-descriptor"))
            self.assertEqual(vm.fs.stat(file).value["size"], 5)
            snapshot = vm.fs.read_directory(root).value
            vm.resources.drop(root)
            self.assertEqual(vm.fs.read_directory_entry(snapshot), ok({"name": "empty", "type": "directory"}))
            self.assertEqual(vm.fs.read_directory_entry(snapshot), ok({"name": "nested", "type": "directory"}))
            self.assertEqual(vm.fs.read_directory_entry(snapshot), ok(None))
        self.assertEqual(len(vm.resources), 0)

    def test_write_create_append_resize_and_errors(self):
        tree = Root({"data": b"a"}, max_bytes=8)
        with host(preopens=[Preopen("/cap", tree, writable=True)],
                  grant=grant({"fs": READ + WRITE}, [DENY])) as vm:
            root = vm.fs.directories()[0][0]
            self.assertEqual(vm.fs.open_at(root, set(), "secret/new", {"create"}, {"write"}), err("access"))
            self.assertEqual(vm.fs.open_at(root, set(), "data", {"create", "exclusive"}, {"write"}), err("exist"))
            file = vm.fs.open_at(root, set(), "new", {"create", "exclusive"}, {"read", "write"}).value
            initial_hash = vm.fs.metadata_hash(file).value
            self.assertEqual(vm.fs.write(file, 2, b"x"), ok(1))
            positional = vm.fs.write_via_stream(file, 1).value
            self.assertEqual(vm.io.write_and_flush(positional, b"B"), ok())
            append = vm.fs.append_via_stream(file).value
            self.assertEqual(vm.io.write_and_flush(append, b"C"), ok())
            self.assertEqual(vm.fs.read(file, 0, 8), ok((b"\0BxC", True)))
            self.assertNotEqual(vm.fs.metadata_hash(file).value, initial_hash)
            self.assertEqual(vm.fs.set_size(file, 3), ok())
            self.assertEqual(vm.fs.sync(file), ok())
            self.assertEqual(vm.fs.advise(file, 0, 0, "normal"), ok())
            failure = vm.io.write_and_flush(append, b"too long")
            self.assertEqual(failure.tag, "err")
            error = failure.value.value
            self.assertEqual(vm.fs.error_code(error), "insufficient-space")
            vm.resources.drop(error)
            source = vm.fs.read_via_stream(file, 1).value
            vm.resources.drop(file)
            with self.assertRaisesRegex(Trap, "invalid-resource"):
                vm.fs.get_type(file)
            self.assertEqual(vm.io.read(source, 8), ok(b"Bx"))
            self.assertEqual(vm.io.read(source, 1), err(Case("closed")))
            vm.cancel()
            self.assertEqual(vm.fs.read_directory(root), err("interrupted"))
        self.assertEqual(len(vm.resources), 0)

    def test_write_grant_never_implies_read(self):
        with host(preopens=[Preopen("/cap", Root({"data": b"secret"}), writable=True)],
                  grant=grant({"fs": WRITE})) as vm:
            directory = vm.fs.directories()[0][0]
            self.assertEqual(vm.fs.read_directory(directory), err("access"))
            self.assertEqual(vm.fs.open_at(directory, set(), "data", set(), {"read"}), err("access"))
            file = vm.fs.open_at(directory, set(), "data", set(), {"write"}).value
            self.assertEqual(vm.fs.stat(file), err("access"))
            self.assertEqual(vm.fs.read(file, 0, 100), err("bad-descriptor"))
            self.assertEqual(vm.fs.write(file, 0, b"x"), ok(1))

    def test_live_handle_limit_precedes_snapshot_and_open_mutations(self):
        tree = Root({"data": b"original"})
        with host(preopens=[Preopen("/cap", tree, writable=True)], fs_handle_limit=3,
                  grant=grant({"fs": READ + WRITE})) as vm:
            [(root, _)] = vm.fs.directories()
            file = vm.fs.open_at(root, set(), "data", set(), {"read", "write"}).value
            snapshot = vm.fs.read_directory(root).value
            exhausted = err("insufficient-space")
            with patch.object(vm.fs, "_allows", side_effect=AssertionError("built a snapshot")):
                self.assertEqual(vm.fs.read_directory(root), exhausted)
            self.assertEqual(vm.fs.open_at(root, set(), "data", set(), {"read"}), exhausted)
            self.assertEqual(vm.fs.open_at(root, set(), "new", {"create"}, {"write"}), exhausted)
            self.assertEqual(vm.fs.open_at(root, set(), "data", {"truncate"}, {"write"}), exhausted)
            self.assertEqual(vm.fs.read(file, 0, 8), ok((b"original", True)))
            self.assertEqual(vm.fs.read_via_stream(file, 0), exhausted)
            self.assertEqual(vm.fs.write_via_stream(file, 0), exhausted)
            self.assertEqual(vm.fs.append_via_stream(file), exhausted)
            self.assertEqual(len(vm.resources), 3)

            vm.resources.drop(snapshot)
            self.assertEqual(vm.fs.open_at(root, set(), "new", set(), {"read"}), err("no-entry"))
            source = vm.fs.read_via_stream(file, 0).value
            self.assertEqual(vm.fs.read_directory(root), exhausted)
            vm.resources.drop(source)
            created = vm.fs.open_at(root, set(), "new", {"create"}, {"write"})
            self.assertEqual(created.tag, "ok")
        self.assertEqual(vm.fs.live_handles, 0)

    def test_preopen_batch_traps_without_allocating_partial_results(self):
        mounts = [Preopen("/cap/first", Root()), Preopen("/cap/second", Root())]
        with host(preopens=mounts, fs_handle_limit=3, grant=grant({"fs": READ})) as vm:
            preopens = vm.fs.directories()
            self.assertEqual(len(preopens), 2)
            with self.assertRaisesRegex(Trap, "resource-limit"):
                vm.fs.directories()
            self.assertEqual(len(vm.resources), 2)
            for descriptor, _ in preopens:
                vm.resources.drop(descriptor)
            self.assertEqual(len(vm.fs.directories()), 2)
