"""Per-user Windows Ollama provisioning for the shared Work setup job."""

import ctypes
import os
import shutil
import stat
import subprocess
import threading
import urllib.parse
import urllib.request
import zipfile
from pathlib import PureWindowsPath

from ..platforms.listener_owner import windows_listener_owned
from ..platforms.windows import CREATE_NO_WINDOW, memory_status
from .work_insights import is_remote_model
from .work_setup import (
    DEFAULT_OLLAMA_URL, IDLE, INSTALLING, MANAGED_PORT, MANAGED_START_WAIT_S, MANAGED_URL,
    MIN_OLLAMA_VERSION, MIN_TOTAL_MEMORY_BYTES, OLLAMA_VERSION, READY, STARTING, SetupError, WorkSetup,
)

ARCHIVE = "ollama-windows-amd64.zip"
ARCHIVE_SIZE = 1_461_155_106
EXPANDED_SIZE = 1_929_981_750
ARCHIVE_DIGEST = "sha256:535193f38f3344e5b08f5d1c171c31ce11aa17f0124ff69ae26d8ec7fe06fa62"


def extract_archive(archive, destination, checkpoint):
    with zipfile.ZipFile(archive) as source:
        seen = set()
        for entry in source.infolist():
            name = entry.filename.rstrip("/")
            parts = name.split("/")
            key = name.casefold()
            if (key in seen or "\\" in entry.orig_filename or "\x00" in entry.orig_filename
                    or any(not part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
                           or any(char in part for char in ':<>"|?*') for part in parts)
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                raise SetupError("verify", detail="archive")
            seen.add(key)
        for entry in source.infolist():
            checkpoint()
            source.extract(entry, destination)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class WindowsWorkSetup(WorkSetup):
    def __init__(self, *, root, **kwargs):
        super().__init__(base_dir=os.path.join(root, "ollama"), cache_dir=os.path.join(root, "work-setup"),
                         launch_agents_dir=root, uid=0, total_memory=lambda: (memory_status() or (0, 0, None))[1],
                         runner=self._run_hidden, **kwargs)
        if not kwargs.get("opener"):
            self.loopback_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open
        self._agent_lock = threading.Lock()
        self._job = None
        self._pid = None

    @staticmethod
    def _run_hidden(*args, **kwargs):
        return subprocess.run(*args, **kwargs, creationflags=CREATE_NO_WINDOW)

    @property
    def binary(self):
        return os.path.join(self.base_dir, OLLAMA_VERSION, "ollama.exe")

    def run(self):
        if self.total_memory() < MIN_TOTAL_MEMORY_BYTES:
            raise SetupError("memory")
        super().run()

    def _owned(self, url, pid=None):
        parsed = urllib.parse.urlsplit(url)
        return windows_listener_owned(parsed.hostname, parsed.port or 11434, pid=pid) is True

    def _has_model(self, url, model):
        payload = self._get_json(url + "/api/tags")
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            return None
        for entry in payload["models"]:
            if isinstance(entry, dict) and any(entry.get(key) in (model, f"{model}:latest") for key in ("name", "model")):
                if is_remote_model(entry):
                    raise SetupError("ollama_offline", detail="remote_model")
                return True
        return False

    def _ollama(self, configured):
        if configured != MANAGED_URL:
            version = self._version(configured)
            if version and version >= MIN_OLLAMA_VERSION and self._owned(configured):
                model = self.get_settings()["model"]
                if self._has_model(configured, model):
                    return configured, None
                cli = self._find_cli()
                return configured, cli or self._install_ollama()
            if configured.rstrip("/") != DEFAULT_OLLAMA_URL:
                raise SetupError("ollama_offline")
        pid = self._pid
        if pid and self._owned(MANAGED_URL, pid):
            return MANAGED_URL, self.binary
        binary = self._install_ollama()
        self._checkpoint()
        self._set(STARTING)
        self.start_agent(binary)
        try:
            for _attempt in range(int(MANAGED_START_WAIT_S / 0.5)):
                self._checkpoint()
                if self._version(MANAGED_URL):
                    pid = self._pid
                    if pid and self._owned(MANAGED_URL, pid):
                        break
                    raise SetupError("ollama_start", detail="port_in_use")
                self.sleep(0.5)
            else:
                raise SetupError("ollama_start", detail="start_timeout")
        except SetupError:
            self.stop_agent()
            raise
        if configured != MANAGED_URL:
            self.set_ollama_url(MANAGED_URL)
        return MANAGED_URL, binary

    def _find_cli(self):
        installed = os.path.join(os.path.dirname(self.base_dir), "..", "Programs", "Ollama", "ollama.exe")
        for path in (os.path.abspath(installed), shutil.which("ollama.exe")):
            if path and os.path.isabs(path) and os.path.isfile(path) and self._signed_by_ollama(path):
                return path
        return None

    def _signed_by_ollama(self, path):
        script = ("$s=Get-AuthenticodeSignature -LiteralPath $env:TOKEN_METER_OLLAMA_VERIFY; "
                  "if ($s.Status -ne 'Valid' -or "
                  "$s.SignerCertificate.Subject -notlike 'CN=Ollama Inc., O=Ollama Inc.,*') { exit 1 }")
        try:
            env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
            env["TOKEN_METER_OLLAMA_VERIFY"] = path
            result = self.runner(
                [powershell(), "-NoProfile", "-NonInteractive", "-Command", script],
                env=env, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def _install_ollama(self):
        if os.path.isfile(self.binary) and self._signed_by_ollama(self.binary):
            return self.binary
        os.makedirs(self.cache_dir, exist_ok=True)
        os.makedirs(self.base_dir, exist_ok=True)
        archive = os.path.join(self.cache_dir, f"ollama-{OLLAMA_VERSION}-windows-amd64.zip")
        existing = os.path.getsize(archive) if os.path.isfile(archive) else 0
        needed = max(0, ARCHIVE_SIZE - existing) + EXPANDED_SIZE
        if self.disk_free(self.cache_dir) < needed:
            raise SetupError("disk_space", needed_bytes=needed)
        self._set(INSTALLING, total_bytes=ARCHIVE_SIZE)
        self._download(f"https://github.com/ollama/ollama/releases/download/v{OLLAMA_VERSION}/{ARCHIVE}",
                       archive, ARCHIVE_SIZE, ARCHIVE_DIGEST, 0)
        final = os.path.dirname(self.binary)
        partial = final + ".partial"
        shutil.rmtree(partial, ignore_errors=True)
        try:
            extract_archive(archive, partial, self._checkpoint)
            if not self._signed_by_ollama(os.path.join(partial, "ollama.exe")):
                raise SetupError("verify", detail="signature")
            self._checkpoint()
            if os.path.isdir(final):
                shutil.rmtree(final)
            os.replace(partial, final)
        except (zipfile.BadZipFile, OSError) as error:
            raise SetupError("verify", detail="archive") from error
        finally:
            shutil.rmtree(partial, ignore_errors=True)
        os.remove(archive)
        return self.binary

    def _import(self, cli, url, model, folder):
        self._checkpoint()
        pid = self._pid if url == MANAGED_URL else None
        if (url == MANAGED_URL and not pid) or not self._owned(url, pid):
            raise SetupError("ollama_offline")
        env = {key: value for key, value in os.environ.items() if key.upper() not in
               {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}}
        env["OLLAMA_HOST"] = url.split("://", 1)[1]
        try:
            with subprocess.Popen(
                [cli, "create", model, "-f", os.path.join(folder, "Modelfile")],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            ) as process:
                deadline = self.clock() + 3 * 3600
                try:
                    while process.poll() is None:
                        self._checkpoint()
                        if self.clock() >= deadline:
                            raise SetupError("import", detail="timeout")
                        self._cancel.wait(0.5)
                finally:
                    if process.poll() is None:
                        process.kill()
                if process.returncode != 0 or not self._has_model(url, model):
                    raise SetupError("import", detail="import_failed")
        except (OSError, subprocess.SubprocessError) as error:
            raise SetupError("import", detail="import_failed") from error

    def _retire(self, cli, url, model):
        # This is the first Windows model and its private store has no old defaults.
        pass

    def start_agent(self, binary):
        with self._agent_lock:
            self._stop_job()
            self._checkpoint()
            os.makedirs(self.models_dir, exist_ok=True)
            env = {key: value for key, value in os.environ.items() if not key.upper().startswith("OLLAMA_")}
            env.update(OLLAMA_HOST=f"127.0.0.1:{MANAGED_PORT}", OLLAMA_MODELS=self.models_dir,
                       OLLAMA_MAX_LOADED_MODELS="1", OLLAMA_NUM_PARALLEL="1", OLLAMA_NO_CLOUD="1")
            try:
                self._job, self._pid = launch_in_job(binary, env)
            except OSError as error:
                raise SetupError("ollama_start") from error

    def _stop_job(self):
        if self._job:
            self._job.Close()
        self._job = self._pid = None

    def stop_agent(self):
        with self._agent_lock:
            running = self._job is not None
            self._stop_job()
        with self._lock:
            if self._state["state"] == READY:
                self._state = dict(self._state, state=IDLE)
        return running


def powershell():
    return os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def launch_in_job(binary, env):
    """Assign Ollama to a kill-on-close job before any of its code runs."""
    import _winapi
    import msvcrt
    from ctypes import wintypes as W

    class BasicLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", W.DWORD),
                    ("min_working_set", ctypes.c_size_t), ("max_working_set", ctypes.c_size_t),
                    ("process_limit", W.DWORD), ("affinity", ctypes.c_size_t),
                    ("priority", W.DWORD), ("scheduling", W.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, W.LPCWSTR]
    kernel.CreateJobObjectW.restype = W.HANDLE
    kernel.SetInformationJobObject.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [W.HANDLE, W.HANDLE]
    kernel.ResumeThread.argtypes = [W.HANDLE]
    kernel.ResumeThread.restype = W.DWORD
    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    job = subprocess.Handle(handle)
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    process = thread = None
    try:
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        with open(os.devnull, "r+b") as null:
            inherited = msvcrt.get_osfhandle(null.fileno())
            os.set_handle_inheritable(inherited, True)
            startup = subprocess.STARTUPINFO(
                dwFlags=subprocess.STARTF_USESTDHANDLES, hStdInput=inherited, hStdOutput=inherited,
                hStdError=inherited, lpAttributeList={"handle_list": [inherited]})
            process, thread, pid, _ = _winapi.CreateProcess(
                binary, subprocess.list2cmdline([binary, "serve"]), None, None, True,
                CREATE_NO_WINDOW | 0x4, env, os.path.dirname(binary), startup)
        if not kernel.AssignProcessToJobObject(job, process) or kernel.ResumeThread(thread) == 0xffffffff:
            raise ctypes.WinError(ctypes.get_last_error())
        return job, pid
    except BaseException:
        try:
            if process is not None:
                _winapi.TerminateProcess(process, 1)
        finally:
            job.Close()
        raise
    finally:
        for opened in (process, thread):
            if opened is not None:
                _winapi.CloseHandle(opened)
