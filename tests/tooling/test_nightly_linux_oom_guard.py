"""Verify the Linux Nightly runner memory safeguards."""

from pathlib import Path
import unittest

try:
    import yaml
except ImportError:
    yaml = None


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/_nightly-build.yml"
LINUX_BUILD_STEPS = {
    "linux": ("Configure and build", "Verify public compiler bootstrap fixed point"),
    "linux-x64-cold-seed": ("Verify cold-seed bootstrap fixed point",),
}


@unittest.skipIf(yaml is None, "PyYAML is required to validate workflow aliases and jobs")
class NightlyLinuxOOMGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def named_step(self, steps, name):
        matches = [step for step in steps if step.get("name") == name]
        self.assertEqual(len(matches), 1, f"Expected one step named {name!r}")
        return matches[0]

    def test_workflow_parses(self):
        self.assertIsInstance(self.jobs, dict)

    def test_all_cache_keys_are_branch_scoped(self):
        for job_name, job in self.jobs.items():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("actions/cache"):
                    with self.subTest(job=job_name, step=step.get("name")):
                        for key in ("key", "restore-keys"):
                            if key in step["with"]:
                                self.assertTrue(step["with"][key].startswith("nightly-${{ inputs.branch }}-"))

    def test_configures_swap_before_building(self):
        for job_name, build_names in LINUX_BUILD_STEPS.items():
            with self.subTest(job=job_name):
                steps = self.jobs[job_name]["steps"]
                swap = self.named_step(steps, "Configure swap space on Linux runner")
                self.assertNotIn("if", swap)
                for name in build_names:
                    self.assertLess(steps.index(swap), steps.index(self.named_step(steps, name)))

                script = swap["run"]
                setup, swapon, verification = script.partition('sudo swapon "$swapfile"\n')
                self.assertTrue(swapon)
                self.assertNotRegex(script, r"!\s+-e\s+/swapfile\b")
                for command in ("free -h", "df -h /", "swapfile=/kova-swapfile"):
                    self.assertIn(command, setup.splitlines())
                self.assertRegex(setup, r"swap_total=.*SwapTotal:.* /proc/meminfo")
                self.assertIn('"$swap_total" -lt 12582912', setup)
                self.assertIn("/proc/swaps", setup)
                self.assertIn('"$disk_free_kib" -lt 20971520', setup)
                self.assertRegex(
                    verification,
                    r'(?m)^swap_total_after=.*SwapTotal:.* /proc/meminfo.*\n'
                    r'free -h\nswapon --show\n'
                    r'if \[\[ "\$swap_total_after" -lt 12582912 \]\]; then\n'
                    r'  if \[\[ "\$disk_free_kib" -lt 20971520 \]\]; then\n'
                    r'    echo "::warning::.*\n'
                    r'  else\n    echo "::error::.*\n    exit 1$',
                )

    def test_build_and_bootstrap_use_one_codegen_worker(self):
        for job_name, build_names in LINUX_BUILD_STEPS.items():
            job = self.jobs[job_name]
            for name in build_names:
                with self.subTest(job=job_name, step=name):
                    step = self.named_step(job["steps"], name)
                    env = {**job.get("env", {}), **step.get("env", {})}
                    self.assertEqual(env.get("KEEL_CGU_JOBS"), "1")

    def test_reports_oom_diagnostics_after_failure(self):
        for job_name, build_names in LINUX_BUILD_STEPS.items():
            with self.subTest(job=job_name):
                steps = self.jobs[job_name]["steps"]
                report = self.named_step(steps, "Report Linux memory and OOM diagnostics")
                self.assertEqual(report.get("if"), "failure()")
                for name in build_names:
                    self.assertLess(steps.index(self.named_step(steps, name)), steps.index(report))
                commands = report["run"].splitlines()
                self.assertIn("free -h", commands)
                self.assertIn("df -h /", commands)
                self.assertIn("swapon --show || true", commands)
                self.assertIn("cat /sys/fs/cgroup/memory.events 2>/dev/null || true", commands)
                self.assertIn(
                    "sudo dmesg -T | grep -iE 'oom|killed process|out of memory' | tail -n 30 || true",
                    commands,
                )
