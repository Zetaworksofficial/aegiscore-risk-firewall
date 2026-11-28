"""
AegisCore :: backend/engine_client.py
=====================================
Engine binary resolution (Windows / Linux / macOS) and the stateless `eval`
client used by the serverless function.

Local mode keeps a long-lived process (see bridge.FirewallProcess) for
sub-millisecond IPC. Serverless mode cannot rely on a background process, so
`EphemeralEngine` spawns the binary for the duration of one HTTP request and
threads the risk snapshot through each `eval` call.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_EXEC_CACHE: dict[str, Path] = {}
# Vercel/Lambda mounts the deployment bundle read-only and leaves only /tmp
# writable, so the executable copy always lives at this fixed path.
TMP_BINARY = Path("/tmp/aegis_firewall")
_EXEC_LOCK = threading.Lock()


def candidates() -> list[str]:
    """Binary names to try, most specific first, per platform."""
    if os.name == "nt" or sys.platform.startswith("win"):
        return ["aegis_firewall.exe", "aegis_firewall"]
    if sys.platform == "darwin":
        return ["aegis_firewall_macos", "aegis_firewall_linux", "aegis_firewall"]
    return ["aegis_firewall_linux", "aegis_firewall"]


def search_dirs() -> list[Path]:
    return [ROOT, ROOT / "api" / "bin", ROOT / "bin"]


def locate() -> Path | None:
    override = os.environ.get("AEGIS_ENGINE")
    if override:
        path = Path(override)
        if path.is_file():
            return path
    for name in candidates():
        for directory in search_dirs():
            path = directory / name
            if path.is_file() and path.stat().st_size > 0:
                return path
    return None


def _sha1(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def ensure_executable(path: Path) -> Path:
    """Return a path guaranteed to be executable.

    Serverless bundles arrive read-only and often without the exec bit, so on
    POSIX the binary is copied to /tmp/aegis_firewall and chmod 0755'd before
    every run. `shutil.copyfile` plus `os.replace` keeps the swap atomic when a
    warm instance handles concurrent requests, and the digest check makes a new
    deployment replace a stale /tmp copy instead of reusing it.
    """
    key = str(path)
    if os.name == "nt" or sys.platform.startswith("win"):
        # Windows needs no exec bit; the .exe is runnable in place.
        return path

    cached = _EXEC_CACHE.get(key)
    if cached is not None and cached.exists():
        return cached

    if not sys.platform.startswith("linux"):
        # macOS local dev: the bundle is writable, chmod in place.
        try:
            if not os.access(path, os.X_OK):
                os.chmod(path, 0o755)
        except OSError:
            pass
        _EXEC_CACHE[key] = path
        return path

    with _EXEC_LOCK:
        try:
            if (
                TMP_BINARY.exists()
                and os.access(TMP_BINARY, os.X_OK)
                and TMP_BINARY.stat().st_size == path.stat().st_size
                and _sha1(TMP_BINARY) == _sha1(path)
            ):
                os.chmod(TMP_BINARY, 0o755)
                _EXEC_CACHE[key] = TMP_BINARY
                return TMP_BINARY

            staging = TMP_BINARY.with_name(f"aegis_firewall.{os.getpid()}.tmp")
            shutil.copyfile(path, staging)
            os.chmod(staging, 0o755)
            os.replace(staging, TMP_BINARY)
            os.chmod(TMP_BINARY, 0o755)
            _EXEC_CACHE[key] = TMP_BINARY
            return TMP_BINARY
        except OSError as exc:
            # Read-only bundle and an unwritable /tmp: last resort is in place.
            try:
                os.chmod(path, 0o755)
            except OSError:
                pass
            if os.access(path, os.X_OK):
                _EXEC_CACHE[key] = path
                return path
            raise RuntimeError(f"engine binary is not executable and cannot be copied: {exc}") from exc


def resolve(allow_build: bool = True) -> Path:
    """Return a runnable engine binary, compiling it locally if necessary."""
    found = locate()
    if found is not None:
        return ensure_executable(found)
    if allow_build:
        import build as build_helper

        if build_helper.build():
            found = locate()
            if found is not None:
                return ensure_executable(found)
    raise RuntimeError(
        "OCaml engine binary not found. Expected one of "
        f"{', '.join(candidates())} in {ROOT}. Run `python build.py` on this machine, "
        "or commit the prebuilt aegis_firewall_linux."
    )


def engine_info() -> dict:
    path = locate()
    return {
        "binary": path.name if path else None,
        "path": str(path) if path else None,
        "platform": sys.platform,
        "available": path is not None,
        "exec_path": str(ensure_executable(path)) if path is not None else None,
    }


class EphemeralEngine:
    """Short-lived engine process for stateless evaluation.

    Usage:
        with EphemeralEngine() as engine:
            resp = engine.eval(risk_state, {"kind": "tick", "price": 412.5})
            risk = resp["new_state"]
    """

    def __init__(self, binary: Path | None = None) -> None:
        self.binary = binary or resolve()
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.msg_id = 0
        self.stderr_tail: list[str] = []

    # -- lifecycle ----------------------------------------------------------
    def __enter__(self) -> "EphemeralEngine":
        self._start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _start(self) -> None:
        self.proc = subprocess.Popen(
            [str(self.binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=str(ROOT),
        )
        threading.Thread(target=self._drain, args=(self.proc,), daemon=True).start()

    def _drain(self, proc: subprocess.Popen) -> None:
        if proc.stderr is None:
            return
        for line in proc.stderr:
            line = line.strip()
            if line:
                self.stderr_tail = (self.stderr_tail + [line])[-12:]

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write('{"op":"shutdown"}\n')
                proc.stdin.flush()
                if proc.stdout is not None:
                    proc.stdout.readline()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass

    # -- stateless call -----------------------------------------------------
    def eval(self, state: dict | None, command: dict) -> dict:
        """Send `{state, command}`, receive `{new_state, decision, latency_us}`."""
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            assert self.proc is not None
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.msg_id += 1
            payload = {"op": "eval", "msg_id": self.msg_id, "command": command}
            if state is not None:
                payload["state"] = state
            wire = json.dumps(payload, separators=(",", ":"))
            t0 = time.perf_counter_ns()
            try:
                self.proc.stdin.write(wire + "\n")
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
            except (BrokenPipeError, OSError) as exc:
                raise RuntimeError(f"engine IPC failure: {exc}") from exc
            wall_us = (time.perf_counter_ns() - t0) / 1000.0
            if not line:
                tail = " | ".join(self.stderr_tail) or "no stderr"
                raise RuntimeError(f"engine closed the stream ({tail})")
            try:
                resp = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"malformed engine response: {line[:200]}") from exc
            if not resp.get("ok", False):
                raise RuntimeError(f"engine rejected eval: {resp.get('error')}")
            resp["_wall_us"] = wall_us
            return resp
