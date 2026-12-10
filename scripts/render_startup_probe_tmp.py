"""Temporary staging-only probe for Python build flags and preflight timing."""

import os
import resource
import subprocess
import sys
from pathlib import Path
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]
CONFIG_CODE = (
    "import sys,sysconfig;print(sys.version);"
    "print(sysconfig.get_config_var('CONFIG_ARGS'));"
    "print(sysconfig.get_config_var('PY_CFLAGS'))"
)
PREFLIGHT_CODE = """
import os
import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
from app.staging_preflight import validate_effective_env

validate_effective_env(os.environ, caller="render-staging")
if os.environ["R2_BUCKET_SUFFIX"] != "-stg":
    raise RuntimeError("[render-staging] R2_BUCKET_SUFFIX harus -stg.")
if os.environ["STORAGE_BACKEND"] not in {"supabase", "dual", "r2"}:
    raise RuntimeError("[render-staging] STORAGE_BACKEND tidak valid.")
if Path(".env.staging").exists():
    raise RuntimeError("[render-staging] Gunakan konfigurasi dari environment Render.")
port = int(os.environ.get("PORT", ""))
if not 1 <= port <= 65535:
    raise RuntimeError("[render-staging] PORT di luar rentang.")
import uvicorn

print(f"STAGING PREFLIGHT PASS python={platform.python_version()}", flush=True)
"""


def _child_cpu_seconds() -> float:
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def _run_probe(label: str, args: list[str], expected: str | None = None) -> None:
    cpu_before = _child_cpu_seconds()
    started = perf_counter()
    result = subprocess.run(
        [sys.executable, *args],
        cwd=ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    wall_ms = (perf_counter() - started) * 1000
    cpu_ms = (_child_cpu_seconds() - cpu_before) * 1000
    if result.returncode:
        print(f"STAGING PROBE {label} failed exit={result.returncode}", flush=True)
        raise SystemExit(result.returncode)
    if expected and expected not in result.stdout:
        print(f"STAGING PROBE {label} missing-marker", flush=True)
        raise SystemExit(1)
    if label == "python-c-sysconfig":
        print(result.stdout.rstrip(), flush=True)
    print(f"STAGING PROBE {label} wall_ms={wall_ms:.3f} cpu_ms={cpu_ms:.3f}", flush=True)
    if expected:
        print(expected, flush=True)


def main() -> None:
    _run_probe("python-c-sysconfig", ["-c", CONFIG_CODE])
    _run_probe("python-c-pass", ["-c", "pass"])
    marker = f"STAGING PREFLIGHT PASS python={sys.version.split()[0]}"
    _run_probe("python-x-importtime-preflight", ["-X", "importtime", "-c", PREFLIGHT_CODE], marker)
    os.execv(sys.executable, [sys.executable, str(ROOT / "scripts" / "run_render_staging.py")])


if __name__ == "__main__":
    main()
