"""Isolated compiler invocation with a fail-fast Z3 tripwire."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

FIXTURES = Path(__file__).resolve().parent
ROOT = FIXTURES.parents[2]


class AssocCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.binary = str(Path(os.environ['KOVA_BIN']).resolve())
        self.cache = self.project / 'cache'
        self.cache.mkdir()
        stub = self.project / 'z3'
        stub.write_text('#!/bin/sh\necho invoked >> "$SOLVER_LOG"\nexit 99\n', encoding="utf-8")
        stub.chmod(0o755)
        self.log = self.project / 'solver.log'
        paths = [p for p in os.get_exec_path() if p and not (Path(p) / 'z3').exists()]
        self.env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / 'std'),
                        KOVA_CACHE_DIR=str(self.cache), KEEL_GLOBAL_CACHE_DIR=str(self.cache),
                        Z3_BIN=str(stub), SOLVER_LOG=str(self.log),
                        PATH=os.pathsep.join([str(self.project), *paths]))

    def invoke(self, command, fixture, expected=0, *flags):
        path = Path(fixture)
        if not path.is_absolute():
            path = FIXTURES / path
        result = subprocess.run(
            [self.binary, command, str(path), *flags], cwd=self.project, env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=90,
        )
        self.assertFalse(self.log.exists(), 'attempted to invoke Z3')
        self.assertEqual(result.returncode, expected, result.stdout)
        return result.stdout

    def check(self, source, error=None):
        main = self.project / 'main.kova'
        main.write_text(source, encoding="utf-8")
        output = self.invoke('check', main, int(error is not None))
        if error:
            self.assertIn(f'[{error}]', output)
        return output
