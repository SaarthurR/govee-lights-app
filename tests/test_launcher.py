"""Offline launcher/update checks. Only temporary HOME, fake server and ports 8771+."""
import importlib.util
import itertools
from contextlib import contextmanager
import os
import signal
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse
from urllib.request import url2pathname

SOURCE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('lights_update', SOURCE / 'launcher/update.py')
update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update)
UPDATE = {'--update-only', '-UpdateOnly'}  # install.sh / install.ps1


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='lights-launch-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.old_here = update.HERE
        update.HERE = self.root
        self.addCleanup(setattr, update, 'HERE', self.old_here)
        (self.root / '.version').write_text('a' * 40)
        (self.root / 'state.json').write_text('{"sentinel":true}')
        (self.root / '.update-available').write_text(json.dumps({'version': 'v2.0', 'sha': 'b' * 40, 'notes': '', 'url': update.RELEASES}))
        self.archive = os.urandom(300_000)
        for kind in ('.tar.gz', '.zip'):
            (self.root / ('b' * 40 + kind)).write_bytes(self.archive)
        self.config = dict(env={'GOVEE_DRY': '1'}, home=str(self.root), label='test', service='foreground',
                           update_archive=self.root.as_uri() + '/{sha}')

    @contextmanager
    def installer(self, action):
        def start(command, **kwargs):
            action(command, **kwargs)
            return MagicMock(wait=MagicMock(return_value=0))
        with patch.object(update.subprocess, 'Popen', side_effect=start), patch.object(update.subprocess, 'run', side_effect=action):
            yield

    def progress(self):
        return json.loads((self.root / '.update-progress').read_text())

    def test_install_downloads_with_progress_then_installs(self):
        seen, runs = [], []
        write = update.write_json
        def record(name, value):
            if name == '.update-progress':
                seen.append(value)
            write(name, value)
        def install(command, **kwargs):
            runs.append(command)
            env = kwargs['env']
            tarball = Path(env.get('GOVEE_ZIP') or url2pathname(urlparse(env['GOVEE_TARBALL']).path))
            self.assertEqual(tarball.read_bytes(), self.archive)  # the installer gets the file the page watched download
            (self.root / '.version').write_text(kwargs['env']['GOVEE_VERSION'])
        with self.installer(install), patch.object(update, 'write_json', record), \
                patch.object(update.time, 'monotonic', side_effect=itertools.count()):
            self.assertTrue(update.install(self.config))
        self.assertEqual(len(runs), 1)
        downloading = [p['progress'] for p in seen if p['stage'] == 'downloading']
        self.assertEqual(downloading[0], 0)
        self.assertEqual(downloading[-1], 1)
        self.assertEqual(downloading, sorted(downloading))
        self.assertGreater(len(set(downloading)), 3, 'real steps from the download, not one jump')
        self.assertEqual(seen[-1], {'stage': 'installing', 'sha': 'b' * 40})
        self.assertEqual((self.root / '.version').read_text(), 'b' * 40)
        self.assertEqual((self.root / '.version-name').read_text(), 'v2.0')
        self.assertFalse((self.root / '.update-available').exists())
        self.assertFalse((self.root / '.update-progress').exists())

    def test_install_needs_a_found_release(self):
        (self.root / '.update-available').unlink()
        with self.installer(lambda *a, **k: self.fail('nothing to install')):
            self.assertFalse(update.install(self.config))
        self.assertEqual(self.progress()['stage'], 'error')

    def test_failed_install_rolls_back_and_says_so(self):
        def fail(command, **kwargs):
            if UPDATE & set(command):
                (self.root / '.version').write_text('broken')
                (self.root / 'extra.py').touch()
                raise subprocess.CalledProcessError(1, command)
        with self.installer(fail):
            self.assertFalse(update.install(self.config))
        self.assertEqual((self.root / '.version').read_text(), 'a' * 40)
        self.assertFalse((self.root / 'extra.py').exists())
        self.assertFalse((self.root / '.version-name').exists())
        self.assertEqual((self.root / 'state.json').read_text(), '{"sentinel":true}')
        self.assertEqual(self.progress(), {'stage': 'error', 'sha': 'b' * 40, 'message': "The update couldn't be installed, so Lights stays on the version you have."})
        self.assertTrue((self.root / '.update-available').exists(), 'Update stays on offer to try again')

    def test_failed_download_leaves_the_app_alone(self):
        for kind in ('.tar.gz', '.zip'):  # Windows downloads the zip
            (self.root / ('b' * 40 + kind)).unlink()
        with self.installer(lambda *a, **k: self.fail('installer must not run without a download')):
            self.assertFalse(update.install(self.config))
        self.assertEqual((self.root / '.version').read_text(), 'a' * 40)
        self.assertIn('download', self.progress()['message'])
        self.assertIn('Update failed', (self.root / 'lights.log').read_text())

    def test_startup_failure_rolls_back(self):
        calls = []
        def restart():
            calls.append((self.root / '.version').read_text())
            if len(calls) == 1:
                raise RuntimeError('new server failed')
        def install(command, **kwargs):
            if UPDATE & set(command):
                (self.root / '.version').write_text('b' * 40)
        with self.installer(install):
            self.assertFalse(update.install(self.config, restart=restart))
        self.assertEqual(calls, ['b' * 40, 'a' * 40])
        self.assertEqual(self.progress()['stage'], 'error')

    def test_failures_log_and_preserve_bad_state(self):
        bad = self.root / 'state.json.bad'
        bad.write_text('original corruption')
        self.config['env']['GOVEE_STATE'] = str(self.root / 'custom.json')
        custom_bad = self.root / 'custom.json.bad'
        custom_bad.write_text('original custom corruption')
        log = self.root / 'lights.log'
        log.write_text('older log\n')
        def fail(command, **kwargs):
            if UPDATE & set(command):
                kwargs['stdout'].write('installer stdout and stderr\n')
                self.assertEqual(kwargs['stderr'], subprocess.STDOUT)
                bad.write_text('new corruption')
                custom_bad.write_text('new custom corruption')
                raise subprocess.CalledProcessError(3, command)
        with self.installer(fail):
            self.assertFalse(update.install(self.config))
        self.assertEqual(bad.read_text(), 'new corruption')
        self.assertEqual(custom_bad.read_text(), 'new custom corruption')
        self.assertTrue(log.read_text().startswith('older log\ninstaller stdout and stderr\n'))
        self.assertIn('exit status 3', log.read_text())

    def test_log_write_failure_does_not_prevent_rollback(self):
        real_open = Path.open
        log_opens = []
        def open_file(path, *args, **kwargs):
            if path == self.root / 'lights.log':
                log_opens.append(path)
                if len(log_opens) > 1:
                    raise OSError('log is unwritable')
            return real_open(path, *args, **kwargs)
        def fail(command, **kwargs):
            if UPDATE & set(command):
                (self.root / '.version').write_text('broken')
                raise subprocess.CalledProcessError(3, command)
        with patch.object(Path, 'open', open_file), patch.object(update.subprocess, 'Popen', side_effect=fail), \
             patch.object(update.subprocess, 'run', side_effect=fail):
            self.assertFalse(update.install(self.config))
        self.assertEqual((self.root / '.version').read_text(), 'a' * 40)
        self.assertEqual(self.progress()['stage'], 'error')

    @unittest.skipIf(os.name == 'nt', 'POSIX process groups only')
    def test_timeout_kills_installer_group_before_rollback(self):
        process = MagicMock(pid=12345)
        process.wait.side_effect = [subprocess.TimeoutExpired('installer', 180), 0]
        with patch.object(update.subprocess, 'Popen', return_value=process) as start, \
             patch.object(update.subprocess, 'run') as rebuild, patch.object(update.os, 'killpg') as kill:
            self.assertFalse(update.install(self.config))
        self.assertTrue(start.call_args.kwargs['start_new_session'])
        kill.assert_called_once_with(12345, signal.SIGKILL)
        self.assertEqual(process.wait.call_count, 2)
        rebuild.assert_called_once()
        self.assertIn('timed out', (self.root / 'lights.log').read_text())

    def test_windows_installer_uses_run_without_posix_session(self):
        windows = MagicMock(wraps=update.os)
        windows.name = 'nt'
        windows.killpg = MagicMock()
        with patch.object(update, 'os', windows), patch.object(update.subprocess, 'run') as run, \
             patch.object(update.subprocess, 'Popen') as start:
            self.assertTrue(update.install(self.config))
        start.assert_not_called()
        self.assertEqual(run.call_args.args[0][0], 'powershell.exe')
        self.assertTrue(run.call_args.kwargs['env']['GOVEE_ZIP'].endswith('app.zip'))  # a local path install.ps1 copies
        self.assertNotIn('start_new_session', run.call_args.kwargs)
        windows.killpg.assert_not_called()

    def test_repeated_open_and_busy_port(self):
        shutil.copytree(SOURCE / 'launcher', self.root / 'launcher')
        self.config.update(start=[])
        (self.root / '.launcher.json').write_text(json.dumps(self.config))
        (self.root / 'server.py').write_text('''import os
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer
from pathlib import Path
Path('started').open('a').write('start' + chr(10))
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'{}')
    def log_message(self, *args): pass
TCPServer.allow_reuse_address = True
TCPServer(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()
''')
        for port in range(8771, 8900):
            busy = socket.socket()
            try:
                busy.bind(('127.0.0.1', port)); busy.listen()
                with socket.socket() as probe:
                    probe.bind(('127.0.0.1', port + 1))
                break
            except OSError:
                busy.close()
                continue
        else:
            self.fail('No spare test ports')
        self.addCleanup(busy.close)
        (self.root / '.port').write_text(str(port))
        command = [sys.executable, str(self.root / 'launcher/launch.py')]
        service = subprocess.Popen(command + ['--server'])
        procs = []
        try:
            for _ in range(50):
                if (self.root / 'started').exists():
                    break
                time.sleep(.1)
            procs = [subprocess.Popen(command + ['--url'], stdout=subprocess.PIPE) for _ in range(3)]
            urls = [p.communicate(timeout=15)[0].decode().strip() for p in procs]
            self.assertEqual(urls, [f'http://localhost:{port + 1}'] * 3)
            self.assertEqual((self.root / 'started').read_text(), 'start\n')
        finally:
            subprocess.run(command + ['--stop'], check=True, timeout=30)
            service.wait(timeout=15)
            for process in procs:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=5)
        with self.assertRaises(OSError):  # the server child stopped too
            socket.create_connection(('127.0.0.1', port + 1), timeout=1).close()


if __name__ == '__main__':
    unittest.main()
