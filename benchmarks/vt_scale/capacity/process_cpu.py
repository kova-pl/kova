"""Read a live process's user plus system CPU time in nanoseconds."""
import ctypes
import os
import sys


def process_cpu_ns(pid):
    if sys.platform == 'darwin':
        class RusageInfoV0(ctypes.Structure):
            _fields_ = [('uuid', ctypes.c_ubyte * 16), ('user', ctypes.c_uint64),
                        ('system', ctypes.c_uint64), ('pkg_idle_wkups', ctypes.c_uint64),
                        ('interrupt_wkups', ctypes.c_uint64), ('pageins', ctypes.c_uint64),
                        ('wired', ctypes.c_uint64), ('resident', ctypes.c_uint64),
                        ('phys_footprint', ctypes.c_uint64), ('proc_start', ctypes.c_uint64),
                        ('proc_exit', ctypes.c_uint64)]
        info = RusageInfoV0()
        lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
        lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        if lib.proc_pid_rusage(pid, 0, ctypes.byref(info)):
            raise OSError(ctypes.get_errno(), 'proc_pid_rusage failed')
        class Timebase(ctypes.Structure):
            _fields_ = [('numer', ctypes.c_uint32), ('denom', ctypes.c_uint32)]
        timebase = Timebase()
        if ctypes.CDLL(None).mach_timebase_info(ctypes.byref(timebase)) or not timebase.denom:
            raise RuntimeError('mach_timebase_info failed')
        return (info.user + info.system) * timebase.numer // timebase.denom
    if sys.platform.startswith('linux'):
        stat = open(f'/proc/{pid}/stat').read().rsplit(')', 1)[1].split()
        return (int(stat[11]) + int(stat[12])) * 1_000_000_000 // os.sysconf('SC_CLK_TCK')
    raise RuntimeError(f'live process CPU sampling unsupported on {sys.platform}')
