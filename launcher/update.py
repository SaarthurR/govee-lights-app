"""Release checks and installer reuse; no light commands or state-file writes."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent.parent
PYTHON = str(Path(sys.executable).with_name('python.exe')) if os.name == 'nt' else sys.executable
HIDDEN = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
REPO = 'https://api.github.com/repos/SaarthurR/govee-lights-app'
RELEASE = REPO + '/releases/latest'
COMMIT = REPO + '/commits/{tag}'
COMPARE = REPO + '/compare/{base}...{head}'
ARCHIVE = 'https://github.com/SaarthurR/govee-lights-app/archive/{sha}'
RELEASES = 'https://github.com/SaarthurR/govee-lights-app/releases'
# python.org's macOS Python has no CA certificates until "Install Certificates" is run.
CERTS = ssl.create_default_context(cafile='/etc/ssl/cert.pem') if sys.platform == 'darwin' else None
SHA = re.compile('[0-9a-f]{40}')
# Owned by the running app and the page, not the code: an update and its rollback leave these alone.
KEEP = {'.server.lock', 'lights.log', '.auto-update-off', '.last-update-check', '.check-update',
        '.stop-server', '.install-update', '.update-available', '.update-available.tmp', '.update-progress', '.update-progress.tmp'}


def state_files(state):
    saved = (state.name, state.name + '.recovery', state.stem + '-scenes.json')
    return {*saved, *(name + '.tmp' for name in saved), state.name + '.bad', state.with_suffix('.phone-tunnel').name}


def read_json(name):
    try:
        return json.loads((HERE / name).read_text())
    except (OSError, ValueError):
        return None


def write_json(name, value):
    (HERE / (name + '.tmp')).write_text(json.dumps(value))
    (HERE / (name + '.tmp')).replace(HERE / name)  # one step, so the page never reads half a file


def log(line):
    try:
        with (HERE / 'lights.log').open('a') as out:
            out.write(line + '\n')
    except OSError:
        pass


def settings(running=None):
    """running: the version this process started with; .version changes on disk while an update installs."""
    version = running or ((HERE / '.version').read_text().strip() if (HERE / '.version').exists() else 'development')
    found, progress = read_json('.update-available'), read_json('.update-progress')
    return {'version': version,
            'name': (HERE / '.version-name').read_text().strip() if (HERE / '.version-name').exists() else '',
            'can_install': os.environ.get('GOVEE_SELF_UPDATE') == '1',  # set by launch.py, which runs the installer
            'available': {k: found[k] for k in ('version', 'notes', 'url')} if isinstance(found, dict) and found.get('sha') != version else None,
            # the new server starts before launch.py clears the progress; its own install is no longer in progress
            'progress': progress if isinstance(progress, dict) and progress.get('sha') != version else None}


def fetch(url):
    with urlopen(Request(url, headers={'Accept': 'application/vnd.github+json'}), timeout=10, context=CERTS) as response:
        return json.load(response)


def find(config, force=False):
    """Looks for a newer GitHub release and remembers it; never installs. Returns it, or None."""
    checked = HERE / '.last-update-check'
    if not force and checked.exists() and time.time() - checked.stat().st_mtime < 86400:
        return None
    try:
        checked.touch()
        release = fetch(config.get('release_url', RELEASE))
        tag = release['tag_name']
        if type(tag) is not str or not re.fullmatch(r'[\w.+-]{1,64}', tag):
            raise ValueError('Invalid release tag: ' + repr(tag)[:80])
        sha = fetch(config.get('commit_url', COMMIT).format(tag=quote(tag)))['sha']
        if type(sha) is not str or not SHA.fullmatch(sha):
            raise ValueError('Invalid release commit: ' + repr(sha)[:80])
        version = settings()['version']
        if sha == version:
            (HERE / '.version-name').write_text(tag)
        if sha == version or SHA.fullmatch(version) and not newer(config, version, sha):
            (HERE / '.update-available').unlink(missing_ok=True)
            return None
        notes, url = release.get('body'), release.get('html_url')
        write_json('.update-available', {'version': tag, 'sha': sha, 'notes': notes[:20000] if type(notes) is str else '',
                                         'url': url if type(url) is str and url.startswith(RELEASES + '/') else RELEASES})
        return settings()['available']
    except Exception as exc:
        log(f'Update check failed: {exc}')
        try:
            retry = time.time() - 86400 + 3600
            os.utime(checked, (retry, retry))
        except OSError:
            pass
        raise


def newer(config, version, sha):
    """False when this install is already at or past the release, e.g. installed from main after it."""
    try:
        return fetch(config.get('compare_url', COMPARE).format(base=version, head=sha))['status'] in ('ahead', 'diverged')
    except HTTPError:
        return True  # a commit GitHub doesn't know, like a local build


def download(url, path, progress):
    with urlopen(url, timeout=30, context=CERTS) as response, path.open('wb') as out:
        total = int(response.headers.get('Content-Length') or 0)  # GitHub's source archives send none
        done, shown = 0, 0.0
        while chunk := response.read(65536):
            out.write(chunk)
            done += len(chunk)
            if time.monotonic() - shown > .2:
                shown = time.monotonic()
                progress(progress=done / total if total else None, bytes=done)
    if total and done != total:
        raise ValueError(f'Download stopped at {done} of {total} bytes')
    progress(progress=1 if total else None, bytes=done)


def install(config, restart=None):
    """Downloads and installs the release find() stored, writing progress for the page; rolls back on failure."""
    stage = 'downloading'
    sha = None
    def progress(**fields):
        write_json('.update-progress', dict(fields, stage=stage, sha=sha))
    try:
        found = read_json('.update-available') or {}
        sha = found.get('sha')
        if type(sha) is not str or not SHA.fullmatch(sha):
            raise ValueError('No update to install')
        progress(progress=0, bytes=0)
        env = dict(os.environ, **config['env'], HOME=config['home'], GOVEE_VERSION=sha, GOVEE_PYTHON=PYTHON)
        env.update({var: config[key] for key, var in (('release_url', 'GOVEE_RELEASE_URL'), ('commit_url', 'GOVEE_COMMIT_URL'),
                                                      ('compare_url', 'GOVEE_COMPARE_URL'), ('update_archive', 'GOVEE_UPDATE_ARCHIVE')) if key in config})
        windows = os.name == 'nt'
        keep = set(KEEP)
        state = HERE / env.get('GOVEE_STATE', 'state.json')
        for path in (HERE / 'state.json', state, state.resolve()):
            folder = path.parent.resolve()
            if folder == HERE:
                keep |= state_files(path)
            elif HERE in folder.parents:
                keep.add(folder.relative_to(HERE).parts[0])
        with tempfile.TemporaryDirectory(prefix='lights-update-') as temp:
            kind = '.zip' if windows else '.tar.gz'
            archive = Path(temp) / ('app' + kind)
            download(config.get('update_archive', ARCHIVE).format(sha=sha) + kind, archive, progress)
            stage = 'installing'
            progress()
            if windows:
                env['GOVEE_ZIP'] = str(archive)
                command = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(HERE / 'install.ps1'), '-UpdateOnly']
            else:
                env['GOVEE_TARBALL'] = archive.as_uri()
                env['GOVEE_LABEL'] = config['label']
                command = ['sh', str(HERE / 'install.sh'), '--update-only']
            # The installed service stays alive until installation succeeds. Keep a
            # rollback copy of code, excluding state and files owned by running processes.
            backup = Path(temp) / 'old'
            shutil.copytree(HERE, backup, ignore=lambda directory, names: keep if Path(directory) == HERE else {'__pycache__'})
            restarting = False
            try:
                with (HERE / 'lights.log').open('a') as out:
                    if windows:
                        subprocess.run(command, env=env, cwd=temp, check=True, timeout=180,
                                       stdout=out, stderr=subprocess.STDOUT, **HIDDEN)
                    else:
                        process = subprocess.Popen(command, env=env, cwd=temp, start_new_session=True,
                                                   stdout=out, stderr=subprocess.STDOUT)
                        try:
                            code = process.wait(timeout=180)
                        except subprocess.TimeoutExpired:
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            process.wait()
                            raise
                        if code:
                            raise subprocess.CalledProcessError(code, command)
                (HERE / '.version-name').write_text(found['version'])
                if restart:
                    restarting = True
                    restart()
            except Exception:  # logged by the outer handler after rollback
                for path in HERE.iterdir():
                    if path.name not in keep:
                        if path.is_dir(): shutil.rmtree(path)
                        else: path.unlink()
                shutil.copytree(backup, HERE, dirs_exist_ok=True)
                # Restore desktop entries too if the installer failed during build.
                subprocess.run([PYTHON, str(HERE / 'launcher/build.py'), config['service'], config['label']],
                               env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, **HIDDEN)
                if restart and restarting:
                    restart()
                raise
        (HERE / '.update-available').unlink(missing_ok=True)
        (HERE / '.update-progress').unlink(missing_ok=True)
        return True
    except Exception as exc:
        log(f'Update failed: {exc}')
        try:
            write_json('.update-progress', {'stage': 'error', 'sha': sha, 'message': "Couldn't download the update. Check your internet connection and try again."
                                            if stage == 'downloading' else "The update couldn't be installed, so Lights stays on the version you have."})
        except OSError:
            pass
        return False  # Offline, bad downloads and failed installs leave the running app alone.
