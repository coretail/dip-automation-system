"""Measure Python import, staging readiness, memory, and PDF latency."""

import argparse
from importlib.metadata import distributions
import json
import math
import os
from pathlib import Path
import platform
import re
import socket
from statistics import median
import subprocess
import sys
from time import perf_counter, sleep
from uuid import UUID

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.run_staging_8017 import HOST, PORT  # noqa: E402

LOCAL_ORIGIN = f"http://{HOST}:{PORT}"
STAGING_SERVICE = "dip-automation-system-staging"
IMPORT_PROBE = """
import json, socket, ssl
from time import perf_counter
start = perf_counter()

def blocked(*args, **kwargs):
    raise AssertionError('network/client creation during isolated import')

socket.create_connection = blocked
socket.getaddrinfo = blocked
socket.socket.connect = blocked
socket.socket.connect_ex = blocked

import dotenv
dotenv.find_dotenv = lambda *args, **kwargs: ''
dotenv.dotenv_values = lambda *args, **kwargs: {}
dotenv.load_dotenv = lambda *args, **kwargs: False
from app import env_guard
env_guard.find_dotenv_files = lambda: []

import boto3, supabase
boto3.client = blocked
supabase.create_client = blocked

from app.main import app
assert app
print(json.dumps((perf_counter() - start) * 1000))
"""


def measure_import():
    # Keep the OS environment needed to start Python and the lazy-import setting.
    system_keys = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL", "PYTHON_LAZY_IMPORTS"}
    env = {key: value for key, value in os.environ.items() if key in system_keys}
    env.update(
        SUPABASE_URL="https://ci.invalid.supabase.co",
        SUPABASE_KEY="ci-dummy-anon-key",
        SUPABASE_SERVICE_ROLE_KEY="ci-dummy-service-role-key",
        STORAGE_BACKEND="supabase",
    )
    probe = subprocess.run(
        [sys.executable, "-c", IMPORT_PROBE],
        cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=90,
    )
    if probe.returncode or not probe.stdout.strip():
        raise RuntimeError("Import terisolasi gagal.")
    return float(probe.stdout.splitlines()[-1])


def verify_health(client):
    response = client.get("/health", timeout=1)
    return response.status_code == 200 and "server-timing" in response.headers


def measure_pdf(client, product_id):
    started = perf_counter()
    response = client.get(f"/products/{product_id}/bab1/download")
    elapsed_ms = (perf_counter() - started) * 1000
    content_type = response.headers.get("content-type", "").split(";")[0]
    if response.status_code != 200 or content_type != "application/pdf" or not response.content.startswith(b"%PDF-"):
        raise RuntimeError(f"Respons Bab I bukan PDF yang berhasil (HTTP {response.status_code}).")
    return elapsed_ms


def measure_local(client, product_id):
    import psutil

    try:
        listener = socket.create_connection((HOST, PORT), timeout=1)
    except ConnectionRefusedError:
        pass
    else:
        listener.close()
        raise RuntimeError("Port staging lokal sudah dipakai.")
    started = perf_counter()
    server = subprocess.Popen(
        [sys.executable, "scripts/run_staging_8017.py"], cwd=ROOT,
        env={key: value for key, value in os.environ.items() if key != "DIP_BENCHMARK_ACCESS_TOKEN"}
        | {"WEB_CONCURRENCY": "1"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        while server.poll() is None and perf_counter() - started < 90:
            try:
                ready = verify_health(client)
            except httpx.TransportError:
                ready = False
            if ready:
                break
            sleep(0.05)
        else:
            raise RuntimeError("Staging lokal gagal mencapai /health. Periksa launcher staging.")

        startup_ms = (perf_counter() - started) * 1000
        rss_kib = psutil.Process(server.pid).memory_info().rss / 1024
        return startup_ms, rss_kib, measure_pdf(client, product_id), measure_pdf(client, product_id)
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


def render_origin():
    origin = os.environ.get("RENDER_EXTERNAL_URL", "")
    if (
        os.environ.get("RENDER_SERVICE_NAME") != STAGING_SERVICE
        or os.environ.get("DIP_APP_ENV") != "staging"
        or not re.fullmatch(r"https://dip-automation-system-staging(?:-[a-z0-9]+)?\.onrender\.com", origin)
    ):
        raise RuntimeError("Jalankan pengukuran Render dari shell layanan staging DIP.")
    return origin


def metadata(mode):
    commit = os.environ.get("RENDER_GIT_COMMIT") if mode == "render" else None
    if commit is None:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, encoding="utf-8").strip()
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise RuntimeError("Commit benchmark tidak valid.")
    return {
        "mode": mode,
        "commit": commit,
        "python": platform.python_version(),
        "lazy_imports_all": os.environ.get("PYTHON_LAZY_IMPORTS") == "all",
        "dependencies": dict(sorted((dist.metadata["Name"], dist.version) for dist in distributions())),
    }


def summarize(samples):
    result = {}
    for name, series in samples.items():
        if not series:
            continue
        result[name] = {
            "count": len(series), "median": median(series), "min": min(series), "max": max(series),
        }
        if len(series) >= 20:
            result[name]["p95"] = sorted(series)[math.ceil(len(series) * 0.95) - 1]
    return result


def combine_render(paths):
    reports = [json.loads(path.read_text(encoding="utf-8-sig")) for path in paths]
    info = reports[0]["metadata"]
    if info["mode"] != "render" or any(report["metadata"] != info for report in reports):
        raise RuntimeError("Gunakan laporan Render dengan commit, runtime, dan fixture yang sama.")
    samples = {
        name: [value for report in reports for value in report["samples"][name]]
        for name in reports[0]["samples"]
    }
    if len(samples["startup_ms"]) != 5 or len(samples["first_pdf_ms"]) != 5 or len(samples["warm_pdf_ms"]) != 20:
        raise RuntimeError("Laporan gabungan memerlukan lima startup, lima PDF pertama, dan 20 PDF hangat.")
    return info, samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    imports = modes.add_parser("import")
    imports.add_argument("--runs", type=int, default=20)
    local = modes.add_parser("local")
    local.add_argument("--product-id", required=True, type=UUID)
    local.add_argument("--runs", type=int, default=20)
    render = modes.add_parser("render")
    render.add_argument("--product-id", required=True, type=UUID)
    render.add_argument("--startup-ms", required=True, type=float)
    render.add_argument("--peak-rss-kib", required=True, type=int)
    render.add_argument("--warm", type=int, choices=(0, 20), default=0)
    combine = modes.add_parser("combine-render")
    combine.add_argument("reports", type=Path, nargs=5)
    args = parser.parse_args()
    if getattr(args, "runs", 1) < 1:
        parser.error("--runs harus positif.")
    if args.mode == "render" and (
        not math.isfinite(args.startup_ms) or args.startup_ms <= 0 or args.peak_rss_kib <= 0
    ):
        parser.error("Durasi startup dan RSS harus positif dan berhingga.")

    if args.mode == "combine-render":
        info, samples = combine_render(args.reports)
    else:
        info = metadata(args.mode)
        samples = {}
        if args.mode in {"import", "local"}:
            samples["import_ms"] = [measure_import() for _ in range(args.runs)]
        if args.mode in {"local", "render"}:
            info["fixture_product_id"] = str(args.product_id)
            origin = render_origin() if args.mode == "render" else LOCAL_ORIGIN
            token = os.environ.get("DIP_BENCHMARK_ACCESS_TOKEN")
            if not token:
                parser.error("DIP_BENCHMARK_ACCESS_TOKEN diperlukan untuk PDF staging.")
            with httpx.Client(
                base_url=origin, cookies={"access_token": token}, trust_env=False,
                timeout=60, follow_redirects=False,
                limits=httpx.Limits(max_keepalive_connections=0 if args.mode == "local" else 20),
            ) as client:
                if args.mode == "local":
                    runs = [measure_local(client, args.product_id) for _ in range(args.runs)]
                    for name, series in zip(("startup_ms", "rss_at_ready_kib", "first_pdf_ms", "warm_pdf_ms"), zip(*runs)):
                        samples[name] = list(series)
                else:
                    if not verify_health(client):
                        raise RuntimeError("Render staging belum siap.")
                    samples.update(
                        startup_ms=[args.startup_ms], peak_rss_kib=[args.peak_rss_kib],
                        first_pdf_ms=[measure_pdf(client, args.product_id)],
                        warm_pdf_ms=[measure_pdf(client, args.product_id) for _ in range(args.warm)],
                    )
    print(json.dumps({"metadata": info, "samples": samples, "summary": summarize(samples)}, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (httpx.HTTPError, subprocess.SubprocessError, OSError):
        raise SystemExit("Benchmark gagal menjalankan proses atau menghubungi staging.") from None
