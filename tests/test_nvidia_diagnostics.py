"""Offline checks of the shipped driver/socket evidence collector."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / 'LogLiefje.sh'


def diagnostic_module():
    source = SOURCE.read_text()
    body = source.split("<<'LOGLIEFJE_NVIDIA_PY'", 1)[1].split('\n', 1)[1].split('\nLOGLIEFJE_NVIDIA_PY', 1)[0]
    namespace = {'__name__': 'fixture'}
    exec(compile(body, str(SOURCE), 'exec'), namespace)
    return namespace


class NvidiaDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.mod = diagnostic_module()

    def test_generated_yaml_mounts_and_devices_are_checked_once(self):
        spec = '''cdiVersion: 0.6.0
kind: nvidia.com/gpu
containerEdits:
  mounts:
  - hostPath: /run/nvidia-persistenced/socket
    containerPath: /run/nvidia-persistenced/socket
  - hostPath: /usr/lib/x86_64-linux-gnu/libcuda.so.595.99.02
    containerPath: /usr/lib/x86_64-linux-gnu/libcuda.so.595.99.02
devices:
- name: '0'
  containerEdits:
    deviceNodes:
    - hostPath: /dev/nvidia0
      path: /dev/nvidia0
    mounts:
    - hostPath: /run/nvidia-persistenced/socket
      containerPath: /run/nvidia-persistenced/socket
'''
        paths, errors = self.mod['parse_cdi'](spec, 'nvidia.yaml')
        self.assertEqual(set(paths), {'/run/nvidia-persistenced/socket', '/dev/nvidia0',
                                     '/usr/lib/x86_64-linux-gnu/libcuda.so.595.99.02'})
        self.assertEqual(errors, [])

    def test_json_checks_host_paths_and_hook_executables_not_container_destinations(self):
        spec = {'cdiVersion':'0.6.0', 'kind':'nvidia.com/gpu', 'containerEdits': {
            'mounts':[{'hostPath':'/host/libcuda.so.595.112.07', 'containerPath':'/container/libcuda.so'}],
            'deviceNodes':[{'hostPath':'/dev/nvidia0', 'path':'/container/gpu'}],
            'hooks':[{'path':'/usr/bin/nvidia-cdi-hook', 'args':['not-a-mount']}]}}
        paths, errors = self.mod['parse_cdi'](json.dumps(spec), 'nvidia.json')
        self.assertEqual(set(paths), {'/host/libcuda.so.595.112.07', '/dev/nvidia0',
                                     '/usr/bin/nvidia-cdi-hook'})
        self.assertEqual(errors, [])

    def test_quoted_paths_are_data_and_never_evaluated(self):
        text = '''kind: nvidia.com/gpu
containerEdits:
  mounts:
  - hostPath: '/tmp/$(touch SHOULD_NOT_EXIST);literal # file'
  - hostPath: "/tmp/path with spaces"
'''
        paths, errors = self.mod['parse_cdi'](text, 'nvidia.yaml')
        self.assertIn('/tmp/$(touch SHOULD_NOT_EXIST);literal # file', paths)
        self.assertIn('/tmp/path with spaces', paths)
        self.assertEqual(errors, [])

    def test_bad_or_unsupported_specs_do_not_report_a_clean_check(self):
        for text, name in [('not-json', 'nvidia.json'),
                           ('hostPath: relative/path\n', 'nvidia.yaml'),
                           ('hostPath: *unresolved_alias\n', 'nvidia.yaml'),
                           ('hostPath: "unterminated\n', 'nvidia.yaml')]:
            with self.subTest(text=text):
                _, errors = self.mod['parse_cdi'](text, name)
                self.assertTrue(errors)

    def test_raw_failure_keeps_stderr_and_original_exit_code(self):
        result = self.mod['run_capture']([
            sys.executable, '-c',
            'import sys; print("Failed to initialize NVML: Driver/library version mismatch", '
            'file=sys.stderr); print("NVML library version: 595.112"); sys.exit(18)'])
        self.assertEqual(result['rc'], 18)
        self.assertIn('Driver/library version mismatch', result['out'])
        self.assertIn('595.112', result['out'])
        self.assertFalse(result['timed_out'])

    def test_capture_enforces_output_and_time_bounds(self):
        large = self.mod['run_capture']([sys.executable, '-c', 'print("x"*100000)'], limit=1024)
        self.assertTrue(large['truncated'])
        self.assertLessEqual(len(large['out'].encode()), 1200)
        started = time.monotonic()
        slow = self.mod['run_capture']([sys.executable, '-c', 'import time; time.sleep(5)'], seconds=.2)
        self.assertTrue(slow['timed_out'])
        self.assertLess(time.monotonic() - started, 2)

    def test_missing_command_is_explicit(self):
        result = self.mod['run_capture'](['/not/a/real/diagnostic-command'])
        self.assertNotEqual(result['rc'], 0)
        self.assertTrue(result['out'])

    def test_history_inventory_succeeds_without_optional_rotations(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'apt').mkdir()
            expected = [root / 'apt/history.log', root / 'dpkg.log']
            for path in expected:
                path.write_text('fixture history\n')
            command = self.mod['LOG_LIST'].replace('/var/log/', str(root) + '/')
            result = subprocess.run(['sh', '-c', command], capture_output=True, text=True, timeout=3)
            self.assertEqual(result.stdout.splitlines(), [str(path) for path in expected])
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_update_history_preserves_dates_versions_and_unattended_attribution(self):
        history = '''Start-Date: 2026-12-01  06:00:00
Commandline: /usr/bin/unattended-upgrade
Upgrade: libnvidia-compute-595:amd64 (595.84, 595.99.02)
End-Date: 2026-12-01  06:00:10

Start-Date: 2026-12-04  06:58:10
Commandline: /usr/bin/unattended-upgrade --debug
Upgrade: libnvidia-compute-595:amd64 (595.99.02, 595.112.07), unrelated-app:amd64 (1.0, 2.0)
End-Date: 2026-12-04  06:59:28

Start-Date: 2026-12-05  01:10:00
Commandline: apt install nvidia-driver-595 --password=DO-NOT-REPORT
Install: nvidia-driver-595:amd64 (595.112.07)
End-Date: 2026-12-05  01:10:10
'''
        result = '\n'.join(self.mod['package_history'](history, '2026-12-03'))
        self.assertIn('2026-12-04 06:58:10', result)
        self.assertIn('2026-12-04  06:59:28', result)
        self.assertIn('595.99.02', result)
        self.assertIn('595.112.07', result)
        self.assertIn('unattended-upgrade', result)
        self.assertIn('manual/other', result)
        self.assertNotIn('2026-12-01', result)
        self.assertNotIn('unrelated-app', result)
        self.assertNotIn('DO-NOT-REPORT', result)

    def test_cdi_checks_use_same_namespace_and_distinguish_healthy_from_stale(self):
        prefix = ['docker', 'exec', 'a' * 64]
        spec = json.dumps({'kind':'nvidia.com/gpu', 'containerEdits':{'mounts':[
            {'hostPath':'/run/nvidia-persistenced/socket'},
            {'hostPath':'/usr/lib/libcuda.so.595.99.02'}],
            'deviceNodes':[{'hostPath':'/dev/nvidia0', 'path':'/dev/nvidia0'}]}})
        for healthy in (False, True):
            calls = []
            def capture(argv, **kwargs):
                calls.append(argv)
                self.assertEqual(argv[:3], prefix)
                command = argv[3:]
                if command[:2] == ['head', '-c']:
                    out = spec
                elif command[2] == self.mod['CDI_LIST']:
                    out = 'FILE\t/etc/cdi/nvidia.json\n'
                elif command[2] == self.mod['PATH_CHECK']:
                    self.assertEqual(set(command[4:]), {'/dev/nvidia0', '/run/nvidia-persistenced/socket',
                                                        '/usr/lib/libcuda.so.595.99.02'})
                    out = ''.join('PRESENT\n' if healthy or p == '/dev/nvidia0' else 'UNAVAILABLE:1\n'
                                  for p in command[4:])
                else:
                    self.fail('unexpected command in CDI fixture')
                return {'rc':0, 'out':out, 'timed_out':False, 'truncated':False}
            with patch.dict(self.mod, run_capture=capture):
                result = self.mod['cdi_report'](prefix)
            self.assertGreater(len(calls), 0)
            if healthy:
                self.assertIn('3 present; 0 missing/unavailable; 0 unchecked', result)
            else:
                self.assertIn('1 present; 2 missing/unavailable; 0 unchecked', result)
                self.assertIn('/usr/lib/libcuda.so.595.99.02: UNAVAILABLE', result)
                self.assertIn('/run/nvidia-persistenced/socket: UNAVAILABLE', result)

    def test_permission_blocked_cdi_is_not_reported_as_verified(self):
        outcomes = iter([
            {'rc':0, 'out':'FILE\t/etc/cdi/nvidia.yaml\n', 'timed_out':False, 'truncated':False},
            {'rc':1, 'out':'Permission denied', 'timed_out':False, 'truncated':False},
        ])
        with patch.dict(self.mod, run_capture=lambda *args, **kwargs: next(outcomes)):
            result = self.mod['cdi_report']()
        self.assertIn('unavailable/incomplete: exit=1', result)
        self.assertIn('Unparsed/omitted specs remain unverified', result)

    def test_mismatch_report_includes_host_and_wrapper_without_repairs(self):
        calls = []
        def capture(argv, **kwargs):
            calls.append(argv)
            command = argv[3:] if argv[:2] == ['docker', 'exec'] else argv
            rc, out = 0, ''
            if command[0] == 'head':
                out = 'NVRM version: NVIDIA UNIX Open Kernel Module 595.99.02'
            elif command[0] == 'modinfo':
                out = '595.112.07\n'
            elif command[0] == 'dpkg-query':
                out = 'ii  libnvidia-compute-595 595.112.07\n'
            elif command[0] == 'systemctl':
                self.assertEqual(command[1], 'show')
                out = 'ActiveState=inactive\nInactiveEnterTimestamp=Fri 2026-12-04 06:58:20 EST'
            elif command[0] == 'nvidia-smi':
                rc, out = 18, 'Failed to initialize NVML: Driver/library version mismatch\nNVML library version: 595.112'
            elif command[0] == 'sh' and command[2] == self.mod['SOCKET_CHECK']:
                rc, out = 1, 'SOCKET_UNAVAILABLE\nstat: No such file or directory'
            elif command[0] == 'journalctl':
                out = '2026-12-04T11:58:20Z Stopped NVIDIA Persistence Daemon'
            elif command[:2] == ['docker', 'ps']:
                out = 'a'*64 + '\tpodman-gpu2\tnosana/podman:latest\n'
            else:
                self.fail('unexpected command in mismatch fixture')
            return {'rc':rc, 'out':out, 'timed_out':False, 'truncated':False}
        report = io.StringIO()
        with patch.dict(self.mod, run_capture=capture,
                        cdi_report=lambda *args: 'CDI: fixture stale required paths',
                        update_report=lambda *args: 'Update invoker: unattended-upgrade'):
            with contextlib.redirect_stdout(report):
                self.mod['main']()
        result = report.getvalue()
        for expected in ['595.99.02', '595.112.07', 'exit=18', 'Driver/library version mismatch',
                         'host NVIDIA state', 'podman-gpu2 NVIDIA state', 'SOCKET_UNAVAILABLE',
                         'ActiveState=inactive', 'unattended-upgrade']:
            self.assertIn(expected, result)
        self.assertTrue(any(command[:3] == ['docker', 'exec', 'a'*64] for command in calls))
        self.assertFalse(any(command[0] in ('sudo', 'modprobe', 'reboot', 'nvidia-ctk') for command in calls))


if __name__ == '__main__':
    unittest.main()
