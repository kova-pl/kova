import json
import os
import signal
import subprocess
import time
import unittest

if __package__:
    from . import test_daemon_scheduler_singleflight as scheduler
    from . import test_m10_cache_publication as publication
else:
    import test_daemon_scheduler_singleflight as scheduler
    import test_m10_cache_publication as publication


class CrossRootPublication(unittest.TestCase):
    setUp = publication.Publication.setUp
    project = publication.Publication.project
    build = publication.Publication.build
    manifest = publication.Publication.manifest

    def test_release_key(self):
        leader = self.project('debug', 42)
        follower = self.project('release', 42)
        self.build(leader, 42)
        output = follower / 'program.exe'
        for expected, reason in [(0, 'changed --release'), (1, 'identical --release')]:
            with self.subTest(reason=reason):
                result = subprocess.run(
                    [publication.KOVA, 'build', str(follower), '-o', str(output),
                     '--timings', '--format=json', '--release'],
                    cwd=follower, env=self.env, text=True, capture_output=True, timeout=120,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['frontend_whole_hits'], expected, reason)
                self.assertEqual(subprocess.run([str(output)], cwd=follower, timeout=30).returncode, 42)

    def test_relocation_and_recovery(self):
        leader = self.project('leader', 42)
        follower = self.project('follower', 42)
        self.assertEqual(self.build(leader, 42)['frontend_whole_hits'], 0, 'cold cache')
        self.assertGreater(self.build(follower, 42)['frontend_whole_hits'], 0, 'only root changed')
        entries = self.cache / 'frontend-v1/entries'
        candidates = list(entries.glob('*/*.json')) or list((self.cache / 'm22-qdb').glob('*.bpir'))
        self.assertEqual(len(candidates), 1, candidates)
        entry = candidates[0]
        original = entry.read_bytes()
        for reason in ('interrupted', 'corrupt', 'evicted'):
            with self.subTest(reason=reason):
                entry.chmod(0o600)
                if reason == 'corrupt':
                    entry.write_bytes(b'{')
                else:
                    entry.unlink()
                    if reason == 'interrupted':
                        entry.with_name(entry.name + '.tmp').write_bytes(original[:32])
                recovery = self.project(reason, 42)
                self.assertEqual(self.build(recovery, 42)['frontend_whole_hits'], 0, reason)
                if entry.suffix == '.json':
                    self.manifest(entry)
                self.assertGreater(self.build(self.project(reason + '-peer', 42), 42)['frontend_whole_hits'], 0, reason)


    def test_divergent_outputs(self):
        self.build(self.project('first', 42), 42)
        changed = self.build(self.project('second', 43), 43)
        self.assertEqual(changed['frontend_whole_hits'], 0, 'changed source')
        original = self.build(self.project('third', 42), 42)
        self.assertGreater(original['frontend_whole_hits'], 0, 'original graph')


@unittest.skipIf(os.name == 'nt', 'daemon integration requires Unix sockets')
class CrossRootFlights(unittest.TestCase):
    fixture = scheduler.DaemonSchedulerSingleflightTests
    setUp = fixture.setUp
    tearDown = fixture.tearDown
    project = fixture.project
    run_check = fixture.run_check
    status = fixture.status
    test_leader_disconnect = fixture.test_leader_disconnect_preserves_follower_diagnostics_and_exit_code

    def test_request_keys(self):
        self.run_check(self.project('prime'))
        for reason in ('relocated', 'flags', 'environment', 'lockfile', 'source'):
            with self.subTest(reason=reason):
                leader = self.project(reason + '-leader')
                follower = self.project(reason + '-follower')
                if reason == 'lockfile':
                    (follower / 'kova.lock').write_text('version = 1\n')
                if reason == 'source':
                    with (follower / 'src/helper.kova').open('a') as stream:
                        stream.write('\n')
                before = self.status()
                worker = before['workers'][0]['pid']
                clients = []
                os.kill(worker, signal.SIGSTOP)
                try:
                    for root in (leader, follower):
                        flags = ['--json'] if root == follower and reason == 'flags' else []
                        extra = {'KOV_TEST_INPUT': 'changed'} if root == follower and reason == 'environment' else {}
                        clients.append(subprocess.Popen(
                            [scheduler.KOVA, 'check', str(root), *flags], cwd=root,
                            env=scheduler.clean_env(self.cache, self.socket, **extra),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                    time.sleep(0.2)
                finally:
                    os.kill(worker, signal.SIGCONT)
                for client in clients:
                    output = client.communicate(timeout=30)
                    self.assertEqual(client.returncode, 0, output)
                after = self.status()
                hits = int(reason == 'relocated')
                self.assertEqual(after['singleflight_hits'] - before['singleflight_hits'], hits, reason)
                self.assertEqual(after['singleflight_misses'] - before['singleflight_misses'], 2 - hits, reason)


if __name__ == '__main__':
    unittest.main()
