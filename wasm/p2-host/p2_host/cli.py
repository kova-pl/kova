"""Explicitly provisioned CLI inputs and sinks."""

from dataclasses import dataclass, field
from functools import partial

from .core import Trap
from .io import Input, IoFailure, Output, bytes_input


class CliExit(Exception):
    def __init__(self, success):
        self.success = success
        super().__init__(0 if success else 1)


@dataclass
class CliConfig:
    environment: dict = field(default_factory=dict)
    arguments: tuple = ()
    cwd: str | None = None
    stdin: Input | bytes | None = None
    stdout: Output | None = None
    stderr: Output | None = None
    terminals: frozenset = frozenset()
    allow_exit: bool = False


class Cli:
    def __init__(self, host, config):
        self.host = host
        self.config = config
        self.environment = tuple(config.environment.items())
        self.arguments = tuple(config.arguments)
        self.stdin = bytes_input(config.stdin) if isinstance(config.stdin, bytes) else config.stdin

    def get_environment(self):
        return [
            (key, value) for key, value in self.environment
            if self.host.permits("env", "read", "key", key)
        ]

    def get_arguments(self):
        return list(self.arguments)

    def initial_cwd(self):
        path = self.config.cwd
        if path is not None and self.host.permits("fs", "read", "path", path):
            return path
        return None

    def exit(self, status):
        if not self.config.allow_exit:
            raise Trap("cli-exit-denied")
        raise CliExit(status.tag == "ok")

    @staticmethod
    def _deny(name, *_):
        raise IoFailure(f"cli-{name}-denied")

    def get_stdin(self):
        return self.host.io.input(self.stdin or Input(partial(self._deny, "stdin")))

    def get_output(self, name):
        sink = getattr(self.config, name)
        if sink is None:
            deny = partial(self._deny, name)
            return self.host.io.output(Output(deny, deny, deny))
        # Every handle has its own check-write permit.
        return self.host.io.output(Output(sink.write, sink.capacity, sink.flush, sink.ready))

    def get_terminal(self, name):
        stream = self.stdin if name == "stdin" else getattr(self.config, name)
        if stream is not None and name in self.config.terminals:
            kind = "terminal-input" if name == "stdin" else "terminal-output"
            return self.host.resources.add(kind, None)
        return None
