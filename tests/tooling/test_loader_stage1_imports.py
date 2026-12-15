"""Contract checks for logical stage1 imports after the compiler tree move."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
LOADER = ROOT / "compiler" / "loader.kova"


class Stage1ImportResolutionTests(unittest.TestCase):
    def test_projectless_import_keeps_local_candidates_and_skips_host_project(self):
        source = LOADER.read_text(encoding="utf-8")
        candidate = source.split("fn source_candidate(", 1)[1].split("\n}", 1)[0]
        guard = candidate.index('if project == 0 { return "" }')
        self.assertLess(candidate.index("return local"), guard)
        self.assertLess(guard, candidate.index("host_source_path("))
        relative = source.split("fn resolve_relative_import(", 1)[1].split("\n}", 1)[0]
        guard = relative.index("if project == 0 { return candidate }")
        self.assertLess(relative.index("host_path_join(root, nested)"), guard)
        for lookup in ("host_project_root(", "host_project_cache_dir("):
            self.assertLess(guard, relative.index(lookup))

    def test_logical_stage1_probes_compiler_before_legacy_stage1(self):
        source = LOADER.read_text(encoding="utf-8")
        helper = source.split("fn resolve_logical_stage1_import", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn('path_join(source, "compiler")', helper)
        self.assertIn('path_join(source, "stage1")', helper)
        self.assertLess(
            helper.index('path_join(source, "compiler")'),
            helper.index('path_join(source, "stage1")'),
        )

    def test_logical_stage1_probes_source_and_metadata(self):
        source = LOADER.read_text(encoding="utf-8")
        resolution = source.split("fn resolve_module_import", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('let extensions = [".kova", ".bmeta"]', resolution)
        self.assertIn("resolve_logical_stage1_import(st, relative, extension)", resolution)


class RuntimeImportResolutionTests(unittest.TestCase):
    def test_logical_runtime_probes_runtime_before_legacy_rt(self):
        source = LOADER.read_text(encoding="utf-8")
        helper = source.split("fn resolve_logical_runtime_import", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn('host_path_join(host_path_join(source, "runtime"), logical', helper)
        self.assertIn('host_path_join(host_path_join(source, "rt"), logical', helper)
        self.assertLess(
            helper.index('path_join(source, "runtime")'),
            helper.index('path_join(source, "rt")'),
        )

    def test_logical_runtime_probes_source_and_metadata(self):
        source = LOADER.read_text(encoding="utf-8")
        resolution = source.split("fn resolve_module_import", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('let extensions = [".kova", ".bmeta"]', resolution)
        self.assertIn("resolve_logical_runtime_import(st, relative, extension)", resolution)


class CoreImportResolutionTests(unittest.TestCase):
    def setUp(self):
        source = LOADER.read_text(encoding="utf-8")
        self.bundled_core = source.split("fn bundled_core_import", 1)[1].split("\n}\n", 1)[0]
        self.resolution = source.split("fn resolve_module_import", 1)[1].split(
            "\n}\n", 1
        )[0]

    def test_bundled_atomic_and_observation_imports_use_distribution_only(self):
        self.assertIn('name == "core.atomic"', self.bundled_core)
        self.assertIn('name == "core.obs"', self.bundled_core)
        self.assertIn('str_starts_with(name, "core.obs.")', self.bundled_core)
        self.assertIn('let bundled_core = bundled_core_import(name)', self.resolution)
        self.assertIn(
            'if first == "std" || first == "rt" || bundled_core || x_package {',
            self.resolution,
        )
        self.assertNotIn('(first == "core" && name != first)', self.resolution)
        self.assertIn('resolve_logical_runtime_import(st, "rt/atomic", extension)', self.resolution)

    def test_project_core_helpers_precede_distribution_lookup(self):
        # `import core.helpers` from src/main.kova must first probe the
        # project-local src/core/helpers.kova before the bundled core tree.
        relative = self.resolution.index(
            "resolve_relative_import(st, project, dir, root, relative, leaf, extension, package_local)"
        )
        bundled = self.resolution.index(
            'resolve_bundled_import(st, dir, relative, leaf, extension, "")'
        )
        self.assertLess(relative, bundled)

    def test_project_core_extensions_precede_bundled_lookup(self):
        core = self.resolution.index('if first == "core" && !bundled_core {')
        bundled = self.resolution.index(
            'resolve_bundled_import(st, dir, relative, leaf, extension, "")', core
        )
        project_local = self.resolution[core:bundled]
        self.assertIn("for extension in extensions", project_local)
        self.assertIn(
            "resolve_relative_import(st, project, dir, root, relative, leaf, extension, package_local)",
            project_local,
        )
        self.assertNotIn("resolve_bundled_import", project_local)


if __name__ == "__main__":
    unittest.main()
