"""Verify the Linux Nightly runner memory safeguards."""

from pathlib import Path
import re
import unittest

try:
    import yaml
except ImportError:
    yaml = None


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/nightly.yml"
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

    def test_configures_swap_before_building(self):
        for job_name, build_names in LINUX_BUILD_STEPS.items():
            with self.subTest(job=job_name):
                steps = self.jobs[job_name]["steps"]
                swap = self.named_step(steps, "Configure swap space on Linux runner")
                self.assertNotIn("if", swap)
                for name in build_names:
                    self.assertLess(steps.index(swap), steps.index(self.named_step(steps, name)))

                script = swap["run"]
                guard = re.search(
                    r'^if \[\[ "\$swap_total" -lt 12582912 && ! -e /swapfile \]\]; then\n'
                    r"(.*?)^fi$",
                    script,
                    re.MULTILINE | re.DOTALL,
                )
                self.assertIsNotNone(guard, "Expected a 12 GiB threshold and a missing swapfile")
                before_guard = script[:guard.start()].splitlines()
                for command in ("free -h", "df -h /"):
                    self.assertIn(command, before_guard)
                self.assertRegex(script[:guard.start()], r"swap_total=.*SwapTotal:.* /proc/meminfo")

                commands = [line.strip() for line in guard.group(1).splitlines()]
                expected = [
                    "sudo fallocate -l 16G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=16384",
                    "sudo chmod 600 /swapfile",
                    "sudo mkswap /swapfile",
                    "sudo swapon /swapfile",
                    "free -h",
                ]
                self.assertEqual(commands, expected)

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
