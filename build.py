#!/usr/bin/env python3
"""
AegisCore :: build.py
=====================
Compiles engine/firewall.ml into a native binary with only the OCaml toolchain
on PATH. No opam packages, no dune, no external dependencies.

Targets
-------
    python build.py                 local build
                                    Windows -> aegis_firewall.exe
                                    Linux   -> aegis_firewall_linux (static)
                                    macOS   -> aegis_firewall_macos
    python build.py --target linux  force a Linux ELF named aegis_firewall_linux
    python build.py --dynamic       skip -static (smaller, needs host glibc)
    python build.py --stage         copy an existing Linux binary into api/bin/
                                    for the Vercel function bundle (no compiler)
    python build.py --check         verify a binary exists and answers ping

Why static on Linux: serverless platforms run an older glibc than most build
images. A statically linked ELF has no GLIBC symbol requirements at all, so the
same committed binary runs locally, in a container and on Vercel.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "engine" / "firewall.ml"
STAGE_DIR = ROOT / "api" / "bin"


def local_binary_name() -> str:
    if os.name == "nt":
        return "aegis_firewall.exe"
    if sys.platform == "darwin":
        return "aegis_firewall_macos"
    return "aegis_firewall_linux"


def _arg_value(flag: str) -> str | None:
    if flag in sys.argv:
        index = sys.argv.index(flag)
        if index + 1 < len(sys.argv):
            return sys.argv[index + 1]
    return None


TARGET = _arg_value("--target")
BIN_NAME = "aegis_firewall_linux" if TARGET == "linux" else local_binary_name()
BIN = ROOT / BIN_NAME


def find_compiler() -> tuple[str | None, str | None]:
    """Return (compiler_name, path) preferring the native compiler."""
    for name in ("ocamlopt", "ocamlc"):
        for candidate in (name, f"{name}.exe"):
            path = shutil.which(candidate)
            if path:
                return name, path
    return None, None


def ocaml_where(compiler_path: str) -> Path | None:
    try:
        res = subprocess.run([compiler_path, "-where"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (res.stdout or "").strip()
    return Path(out) if res.returncode == 0 and out else None


def unix_flags(compiler_path: str) -> list[str]:
    """Link the `unix` library (ships with the compiler) for a monotonic clock."""
    where = ocaml_where(compiler_path)
    if where is None:
        return []
    has_unix = (where / "unix" / "unix.cmxa").exists() or (where / "unix.cmxa").exists()
    if not has_unix:
        return []
    return ["-I", "+unix", "-alert", "-ocaml_deprecated_auto_include", "unix.cmxa"]


def verify_binary(path: Path = BIN, quiet: bool = False) -> bool:
    if not path.exists():
        if not quiet:
            print(f"[aegiscore] ERROR: expected binary missing -> {path}")
        return False
    size = path.stat().st_size
    if size == 0:
        if not quiet:
            print(f"[aegiscore] ERROR: binary is empty -> {path}")
        return False
    # Real smoke test: the binary must answer one NDJSON ping.
    try:
        probe = subprocess.run(
            [str(path)],
            input='{"op":"ping"}\n',
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[aegiscore] ERROR: binary does not run: {exc}")
        return False
    if probe.returncode != 0 or '"ok":true' not in (probe.stdout or ""):
        tail = (probe.stderr or probe.stdout or "").strip().splitlines()[-3:]
        print(f"[aegiscore] ERROR: binary failed self-probe -> {' | '.join(tail)}")
        return False
    if not quiet:
        print(f"[aegiscore] OK: {path.name} ({size / 1024:.1f} KiB) — ping verified")
    return True


def stage_for_vercel() -> bool:
    """Copy the Linux binary next to the serverless function."""
    source = ROOT / "aegis_firewall_linux"
    if not source.exists():
        print("[aegiscore] ERROR: aegis_firewall_linux not found; build it on Linux x86_64 first")
        return False
    STAGE_DIR.mkdir(parents=True, exist_ok=True)
    target = STAGE_DIR / "aegis_firewall_linux"
    shutil.copy2(source, target)
    os.chmod(target, 0o755)
    print(f"[aegiscore] staged {target.relative_to(ROOT)} for the Vercel bundle")
    return True


def build(verbose: bool = True) -> bool:
    if not SRC.exists():
        print(f"[aegiscore] ERROR: source not found -> {SRC}")
        return False

    if TARGET == "linux" and not sys.platform.startswith("linux"):
        print(
            "[aegiscore] ERROR: `--target linux` must run on a Linux x86_64 host.\n"
            "            A binary built on another OS will not run on Vercel."
        )
        return False

    name, path = find_compiler()
    if not name:
        print(
            "[aegiscore] ERROR: no OCaml compiler on PATH.\n"
            "            Install OCaml (https://ocaml.org/install) or add ocamlopt/ocamlc\n"
            "            to PATH, then re-run: python build.py"
        )
        return False

    if verbose:
        print(f"[aegiscore] compiler: {name} ({path})")

    want_static = (
        sys.platform.startswith("linux")
        and "--dynamic" not in sys.argv
        and BIN_NAME == "aegis_firewall_linux"
    )
    link_flags = ["-ccopt", "-static", "-ccopt", "-s"] if want_static else []
    if want_static and verbose:
        print("[aegiscore] linking statically (no glibc dependency -> serverless safe)")

    tmp = BIN.with_name(BIN.name + ".tmp")
    attempts = [name] + (["ocamlc"] if name == "ocamlopt" else [])
    for compiler in attempts:
        exe = shutil.which(compiler) or shutil.which(f"{compiler}.exe")
        if not exe:
            continue
        cmd = [exe, "-o", str(tmp)] + unix_flags(exe) + link_flags + [str(SRC)]
        if verbose:
            print(f"[aegiscore] {' '.join(cmd)}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        result = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        if result.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            if output:
                print("\n".join(output.splitlines()[-12:]))
            print(f"[aegiscore] {compiler} failed with exit code {result.returncode}")
            continue
        # Static-glibc NSS stub warnings are expected; only surface real output.
        if output and not want_static:
            print("\n".join(output.splitlines()[-12:]))
        os.chmod(tmp, 0o755)
        tmp.replace(BIN)
        if verify_binary(BIN):
            if sys.platform.startswith("linux") and BIN_NAME == "aegis_firewall_linux":
                stage_for_vercel()
            return True
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass
    return False


def main() -> int:
    if "--stage" in sys.argv:
        return 0 if stage_for_vercel() else 1
    if "--check" in sys.argv:
        return 0 if verify_binary() else 1
    ok = build()
    if ok:
        print("[aegiscore] engine ready.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
