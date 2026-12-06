"""Offline regressions for a finite, observable read of a growing node log."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


MAIN = Path(__file__).resolve().parents[1] / 'LogLiefje.sh'
OUTER = 'podman-fixture'
LOGPATH = '/var/lib/containers/storage/overlay-containers/' + 'a' * 64 + '/userdata/ctr.log'


def shipped_function():
    source = Path(os.environ.get('NODE_SCAN_SOURCE', MAIN)).read_text()
    return source.split('# BEGIN NODE LOG SCAN\n', 1)[1].split('# END NODE LOG SCAN', 1)[0]


DOCKER_FIXTURE = r'''
import json, os, pathlib, sys, time
args = sys.argv[1:]
with open(os.environ['SCAN_CALLS'], 'a') as out:
    out.write(json.dumps(args) + '\n')
if len(args) < 4 or args[:2] != ['exec', 'podman-fixture']:
    sys.exit(97)
if args[-1] != os.environ['SCAN_LOGPATH']:
    sys.exit(96)
inner = args[2:]
if 'stat' in inner:
    cmd = inner[inner.index('stat'):]
elif 'head' in inner:
    cmd = inner[inner.index('head'):]
else:
    sys.exit(95)
path = pathlib.Path(os.environ['SCAN_FIXTURE'])
mode = os.environ.get('SCAN_MODE', 'healthy')
if cmd[:3] == ['stat', '-Lc', '%f %s %d %i %Y %Z'] and len(cmd) == 5:
    st = path.stat()
    print('%x %d %d %d %d %d' % (st.st_mode, st.st_size, st.st_dev, st.st_ino, st.st_mtime, st.st_ctime))
elif cmd[:2] == ['head', '-c'] and len(cmd) in (4, 5):
    count = int(cmd[2])
    data = path.read_bytes()
    if mode == 'append':
        with path.open('ab') as out:
            out.write(b'APPENDED-AFTER-SNAPSHOT-MUST-NOT-APPEAR\n')
        data = path.read_bytes()
    elif mode == 'shrink':
        data = data[:37]
        path.write_bytes(data)
    elif mode == 'partial-fail':
        sys.stdout.buffer.write(data[:13])
        sys.stdout.buffer.flush()
        print('Authorization: Bearer DO-NOT-LEAK-DOCKER-ERROR', file=sys.stderr)
        sys.exit(23)
    elif mode == 'hang':
        time.sleep(60)
        sys.exit(98)
    sys.stdout.buffer.write(data[:count])
else:
    # No inspect, environment, wallet/key read, network, or host-state command.
    sys.exit(95)
'''


class NodeScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.bin = self.folder / 'bin'
        self.bin.mkdir()
        self.fixture = self.folder / 'node.log'
        self.status = self.folder / 'status.txt'
        self.calls = self.folder / 'calls.jsonl'
        docker = self.bin / 'docker'
        docker.write_text('#!' + sys.executable + '\n' + DOCKER_FIXTURE)
        docker.chmod(0o755)
        self.environment = dict(os.environ,
            PATH=str(self.bin) + ':' + os.environ['PATH'],
            SCAN_FIXTURE=str(self.fixture), SCAN_CALLS=str(self.calls),
            SCAN_LOGPATH=LOGPATH)

    def command(self, budgets=(3, 1, .2)):
        return [shutil.which('bash'), '-c', shipped_function() +
                '\n_ll_read_node_log "$1" "$2" "$3" "$4" "$5" "$6" "$7"',
                'test', OUTER, LOGPATH, 'fixture-wrapper/fixture-node', str(self.status),
                *map(str, budgets)]

    def recorded_calls(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def check_read_only(self):
        calls = self.recorded_calls()
        commands = ['stat' if 'stat' in call[2:] else 'head' if 'head' in call[2:] else 'unexpected' for call in calls]
        self.assertIn(commands, [['stat', 'head'], ['stat', 'head', 'stat']])
        for call in calls:
            self.assertEqual(call[:2], ['exec', OUTER])
            self.assertEqual(call[-1], LOGPATH)
        return calls

    def run_scan(self, data, mode='healthy', budgets=(3, 1, .2)):
        self.fixture.write_bytes(data)
        proc = subprocess.run(self.command(budgets), env=dict(self.environment, SCAN_MODE=mode),
                              capture_output=True, timeout=6)
        result = json.loads(self.status.read_text())
        self.assertNotIn(b'DO-NOT-LEAK-DOCKER-ERROR', proc.stdout + proc.stderr)
        self.assertNotIn('DO-NOT-LEAK-DOCKER-ERROR', self.status.read_text())
        self.check_read_only()
        return proc, result

    def test_finite_snapshot_returns_exact_bytes(self):
        data = b'2026-12-06T17:00:00Z stderr F normal line\n' + bytes(range(256)) * 257
        proc, status = self.run_scan(data)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, data)
        self.assertEqual(status['initial_bytes'], len(data))
        self.assertEqual(status['delivered_bytes'], len(data))
        self.assertTrue(status['complete'], status)
        self.assertEqual(status['read_exit'], 0)
        self.assertIn(b'fixture-wrapper/fixture-node', proc.stderr)

    def test_bytes_appended_after_snapshot_are_not_followed(self):
        data = b'initial retained log\n' * 4096
        proc, status = self.run_scan(data, 'append')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertGreater(self.fixture.stat().st_size, len(data))
        self.assertEqual(proc.stdout, data)
        self.assertNotIn(b'APPENDED-AFTER-SNAPSHOT', proc.stdout)
        self.assertTrue(status['complete'], status)
        calls = self.recorded_calls()
        head = next(call for call in calls if 'head' in call)
        self.assertEqual(int(head[head.index('-c') + 1]), len(data))

    def test_short_read_and_command_failure_are_explicitly_partial(self):
        for mode, expected_bytes in [('shrink', 37), ('partial-fail', 13)]:
            with self.subTest(mode=mode):
                self.calls.unlink(missing_ok=True)
                data = b'original data\n' * 1024
                proc, status = self.run_scan(data, mode)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(status['complete'], status)
                self.assertEqual(status['initial_bytes'], len(data))
                self.assertEqual(status['delivered_bytes'], expected_bytes)
                self.assertEqual(proc.stdout, data[:expected_bytes])
                self.assertTrue(status['reason'])
                if mode == 'partial-fail':
                    self.assertEqual(status['read_exit'], 23)

    def test_hung_read_has_progress_and_bounded_deadline(self):
        started = time.monotonic()
        proc, status = self.run_scan(b'finite original log\n', 'hang', budgets=(2, .7, .15))
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4)
        self.assertGreater(elapsed, .4)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(status['complete'])
        self.assertEqual(status['delivered_bytes'], 0)
        self.assertGreaterEqual(proc.stderr.count(b'fixture-wrapper/fixture-node'), 2,
                                'progress should remain observable while Docker is hung')
        self.assertTrue(status['reason'])

    def test_blocked_downstream_cannot_defeat_deadline(self):
        self.fixture.write_bytes(b'x' * 2097152)
        proc = subprocess.Popen(self.command((2, .7, .15)), env=self.environment,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            # Deliberately do not consume stdout: an ordinary blocking write would hang.
            proc.wait(timeout=4)
            stderr = proc.stderr.read()
            status = json.loads(self.status.read_text())
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(status['complete'])
            self.assertLess(status['delivered_bytes'], status['initial_bytes'])
            self.assertTrue(status['reason'])
            self.assertIn(b'fixture-wrapper/fixture-node', stderr)
            self.check_read_only()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
            proc.stdout.close()
            proc.stderr.close()


    def test_no_python_fallback_is_bounded_and_marks_unverified_coverage(self):
        for tool in ('timeout', 'date'):
            executable = shutil.which(tool)
            self.assertIsNotNone(executable, tool + ' is required for the supported Ubuntu fallback')
            (self.bin / tool).symlink_to(executable)
        isolated = dict(self.environment, PATH=str(self.bin))
        for mode in ('healthy', 'hang'):
            with self.subTest(mode=mode):
                self.calls.unlink(missing_ok=True)
                data = b'fallback finite content\n' * 10
                self.fixture.write_bytes(data)
                started = time.monotonic()
                proc = subprocess.run(self.command((0.7, 0.5, 0.2)),
                                      env=dict(isolated, SCAN_MODE=mode),
                                      capture_output=True, timeout=4)
                self.assertLess(time.monotonic() - started, 3)
                status = json.loads(self.status.read_text())
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(status['complete'])
                self.assertFalse(status['periodic_progress_available'])
                self.assertIn('python3-unavailable', status['reason'])
                self.assertIsNone(status['delivered_bytes'])
                if mode == 'healthy':
                    self.assertEqual(proc.stdout, data)
                    self.assertEqual(status['read_exit'], 0)
                else:
                    self.assertNotEqual(status['read_exit'], 0)
                    self.assertEqual(proc.stdout, b'')
                self.check_read_only()


if __name__ == '__main__':
    unittest.main()
