"""Compare native event paths using matching self-hosted compiler/runtime pairs."""
import argparse
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'benchmarks/v051'
CASES = {'dyn': 20000, 'controller': 512, 'schedule': 128}


def build(root, work):
    work.mkdir()
    obj = work / 'events.o'
    exe = work / 'events'
    env = {k: v for k, v in os.environ.items() if not k.startswith(('KEEL_', 'KOVA_'))}
    env.update(KEEL_SOURCE_ROOT=str(root), KEEL_INSTALLED_ROOT=str(root),
               KEEL_STD_DIR=str(root / 'std'), KOVA_STD_DIR=str(root / 'std'),
               KEEL_GLOBAL_CACHE_DIR=str(work / 'cache'), KEEL_CGU_COUNT='1')
    subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', '-I', root / 'runtime/abi/include',
                    '-c', SOURCE / 'events.c', '-o', obj], check=True)
    src = work / 'events.kova'
    src.write_bytes((SOURCE / 'events.kova').read_bytes())
    subprocess.run([root / 'build/kova', 'build', src, '--verify-llvm', '--opt=2',
                    '--coro-mode=stackless', f'--link-lib={obj}', '-o', exe],
                   cwd=root, env=env, check=True)
    return exe, env


def sample(exe, env):
    run = subprocess.run([exe], env=env, stdout=subprocess.PIPE, text=True, timeout=15)
    if run.returncode != 42:
        raise RuntimeError(run.returncode)
    result = {}
    for i, ((key, n), line) in enumerate(zip(CASES.items(), run.stdout.splitlines(), strict=True), 1):
        r = json.loads(line)
        c = r['counters']
        if (r['kind'] != i or r['count'] != n or r['checksum'] != n or r['elapsed_ns'] <= 0
                or c['stackless_fallbacks'] or c['stackless_suspends'] != (n if i == 3 else 0)):
            raise ValueError(r)
        result[key] = r
    return result


def summarize(rows):
    out = {}
    for key, count in CASES.items():
        times = sorted(row[key]['elapsed_ns'] / count for row in rows)
        out[key] = dict(median_ns=statistics.median(times), p95_ns=times[math.ceil(.95*len(times))-1],
                        **{k: max(row[key]['counters'][k] for row in rows)
                           for k in ('heap_alloc_total', 'evacuate_bytes', 'stackless_frame_bytes_peak')})
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('baseline_root', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        builds = {label: build(root, Path(tmp) / label) for label, root in
                  [('base', args.baseline_root.resolve()), ('candidate', ROOT)]}
        samples = {label: [] for label in builds}
        for i in range(31):
            for label in (reversed(builds) if i % 2 else builds):
                row = sample(*builds[label])
                if i:
                    samples[label].append(row)
    stats = {label: summarize(rows) for label, rows in samples.items()}
    args.output.write_text(json.dumps(dict(summary=stats, samples=samples), indent=2))
    print(json.dumps(stats, indent=2))
    for key in CASES:
        if not stats['base'][key]['heap_alloc_total'] and stats['candidate'][key]['heap_alloc_total']:
            raise SystemExit(f'{key} introduced heap allocation')


if __name__ == '__main__':
    main()
