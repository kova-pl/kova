"""WASI wall-clock and monotonic time in nanoseconds."""

import math
import time


def datetime(nanoseconds):
    seconds, nanos = divmod(nanoseconds, 1_000_000_000)
    return {"seconds": seconds, "nanoseconds": nanos}


def resolution(name):
    return max(1, math.ceil(time.get_clock_info(name).resolution * 1_000_000_000))


class Clocks:
    def __init__(self, io):
        self.io = io

    def monotonic_now(self):
        return time.monotonic_ns()

    def monotonic_resolution(self):
        return resolution("monotonic")

    def wall_now(self):
        return datetime(time.time_ns())

    def wall_resolution(self):
        return datetime(resolution("time"))

    def subscribe_instant(self, when):
        return self.io.timer(when)

    def subscribe_duration(self, duration):
        return self.subscribe_instant(self.monotonic_now() + duration)
