"""Supervise an outbound srv.us SSH tunnel with a dedicated installation key."""
import hashlib
import io
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import threading
from urllib.request import urlopen
from zipfile import ZipFile


HOST = "srv.us"
# Pin the service's Ed25519 host key so first use is noninteractive and fails closed.
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIpS9PVjoJ6ZkrOkE7+kwipzwk658AP53s2u2LyZGniR"
BANNER = re.compile(r"^1: (https://[a-z2-7]{26}\.srv\.us)/")
WINDOWS_RELEASE = "10.4.0.0p1-Preview"
WINDOWS_ASSETS = {
    "AMD64": ("Win64", "b67ff8becd203502190ec42ac7787c24c2cd3325ed7700485fe7a1c83d2a7957"),
    "ARM64": ("ARM64", "d2b1928225479fec9e0c938f527fdb5ed676446cca1bbcc5af84aca1f272842e"),
    "X86": ("Win32", "4f7218ec8f1df9217ed17fbfaf16057d7d40559a04eeae710ce234feabbd618b"),
}
HIDDEN = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def ssh_tools(folder):
    ssh, keygen = shutil.which("ssh"), shutil.which("ssh-keygen")
    if ssh and keygen:
        return ssh, keygen
    if os.name != "nt":
        raise FileNotFoundError("OpenSSH client required")
    arch = os.environ.get("PROCESSOR_ARCHITEW6432", platform.machine()).upper()
    if arch not in WINDOWS_ASSETS:
        raise FileNotFoundError("No OpenSSH client for this architecture")
    asset, digest = WINDOWS_ASSETS[arch]
    package = f"OpenSSH-{asset}"
    tools = folder / f"{package}-{WINDOWS_RELEASE}"
    if not tools.is_dir():
        url = f"https://github.com/PowerShell/Win32-OpenSSH/releases/download/{WINDOWS_RELEASE}/{package}.zip"
        with urlopen(url, timeout=20) as response:
            data = response.read(16 * 1024 * 1024)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("OpenSSH checksum mismatch")
        with ZipFile(io.BytesIO(data)) as archive, tempfile.TemporaryDirectory(dir=folder) as temp:
            staging = Path(temp) / package
            staging.mkdir()
            for name in ("ssh.exe", "ssh-keygen.exe", "libcrypto.dll", "LICENSE.txt", "NOTICE.txt"):
                (staging / name).write_bytes(archive.read(f"{package}/{name}"))
            staging.rename(tools)
    return str(tools / "ssh.exe"), str(tools / "ssh-keygen.exe")


def windows_job(process):
    """Terminate SSH even when Windows stops the server with TerminateProcess."""
    if os.name != "nt":
        return lambda: None
    import ctypes as c
    from ctypes import wintypes as w

    class BasicLimits(c.Structure):
        _fields_ = [("user_time", c.c_longlong * 2), ("flags", w.DWORD),
                    ("working_set", c.c_size_t * 2), ("active", w.DWORD),
                    ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]

    class Limits(c.Structure):
        _fields_ = [("basic", BasicLimits), ("io", c.c_ulonglong * 6), ("memory", c.c_size_t * 4)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    limits = Limits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not job:
        raise c.WinError(c.get_last_error())
    if not (kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, int(process._handle))):
        exc = c.WinError(c.get_last_error())
        kernel.CloseHandle(job)
        raise exc
    return lambda: kernel.CloseHandle(job)


class Tunnel:
    def __init__(self, folder, port):
        self.folder, self.port = folder, port
        self.cv = threading.Condition()
        self.enabled = self.closed = False
        self.process = self.url = None
        self.stop_timer = None
        self.error = ""
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def configure(self, enabled, drain=0):
        with self.cv:
            if self.enabled != enabled:
                if self.stop_timer:
                    self.stop_timer.cancel()
                    self.stop_timer = None
                self.enabled = enabled
                self.error = ""
                if not enabled and self.process:
                    if drain and self.url:
                        self.stop_timer = threading.Timer(drain, self.stop_disabled, [self.process])
                        self.stop_timer.daemon = True
                        self.stop_timer.start()
                    else:
                        self.process.terminate()
                self.cv.notify_all()

    def stop_disabled(self, process):
        with self.cv:
            if not self.enabled and self.process is process:
                process.terminate()

    def close(self):
        with self.cv:
            self.enabled = False
            self.closed = True
            if self.stop_timer:
                self.stop_timer.cancel()
            if self.process:
                self.process.terminate()
            self.cv.notify_all()
        self.worker.join(timeout=3)

    def command(self):
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        ssh, keygen = ssh_tools(self.folder)
        key = self.folder / "identity"
        if not key.exists():
            subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15, **HIDDEN)
        known = self.folder / "known_hosts"
        known.write_text(f"{HOST} {HOST_KEY}\n", encoding="ascii")
        return [ssh, "-F", os.devnull, "-T", "-i", str(key),
                "-o", f'UserKnownHostsFile="{known.as_posix()}"', "-o", "GlobalKnownHostsFile=none",
                "-o", "StrictHostKeyChecking=yes",
                "-o", "HostKeyAlgorithms=ssh-ed25519", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                "-o", "IdentityAgent=none", "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=5",
                "-o", "ServerAliveInterval=2", "-o", "ServerAliveCountMax=2",
                "-R", f"1:127.0.0.1:{self.port}", f"nomatch@{HOST}"]

    def connect(self):
        command = self.command()
        with self.cv:
            if not self.enabled:
                return
            proc = self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                  stdin=subprocess.DEVNULL, text=True, **HIDDEN)
        close_job = lambda: None
        timer = threading.Timer(7, proc.kill)  # if SSH never announces a URL
        timer.daemon = True
        try:
            close_job = windows_job(proc)
            timer.start()
            with proc.stdout:
                for line in proc.stdout:
                    match = BANNER.match(line)
                    if match:
                        timer.cancel()
                        with self.cv:
                            if self.enabled:
                                self.url, self.error = match[1], ""
        finally:
            timer.cancel()
            proc.kill()
            proc.wait()
            close_job()
            with self.cv:
                self.process = self.url = None

    def run(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.enabled or self.closed)
                if self.closed:
                    return
            problem = "Can’t connect to srv.us. Retrying…"
            try:
                self.connect()
            except FileNotFoundError:
                problem = "OpenSSH client unavailable. Retrying…"
            except Exception:  # a failed connection must never end the supervisor
                pass
            with self.cv:
                if self.enabled:
                    self.error = problem
                    self.cv.wait(timeout=1)
