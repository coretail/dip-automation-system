"""Verifikasi impor PDF tertunda, berulang, paralel, dan gagal secara bersih."""

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


_BOOTSTRAP = r'''
import os
import sys

import dotenv
dotenv.load_dotenv = lambda *args, **kwargs: False
from app import env_guard
env_guard.find_dotenv_files = lambda: []

os.environ["SUPABASE_URL"] = "https://ci.invalid.supabase.co"
os.environ["SUPABASE_KEY"] = "ci-dummy-anon-key"
os.environ["SUPABASE_SERVICE_ROLE_KEY"] = "ci-dummy-service-role-key"
os.environ["STORAGE_BACKEND"] = "supabase"
os.makedirs(os.path.join(os.getcwd(), "app", "static"), exist_ok=True)

import app.main
from app import bab2_pdf

assert "pypdf" not in sys.modules
assert "openpyxl" not in sys.modules
'''


def _run_child(scenario: str) -> None:
    env = os.environ.copy()
    env.pop("DIP_APP_ENV", None)
    repo_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(
        value for value in (repo_root, env.get("PYTHONPATH")) if value
    )
    with tempfile.TemporaryDirectory() as temp_dir:
        result = subprocess.run(
            [sys.executable, "-c", _BOOTSTRAP + "\n" + scenario],
            capture_output=True,
            text=True,
            env=env,
            cwd=temp_dir,
            check=False,
        )
    if result.returncode:
        safe_stderr = result.stderr
        for value in env.values():
            if value and len(value) >= 4:
                safe_stderr = safe_stderr.replace(value, "[REDACTED]")
        failure_line = next(
            (line for line in reversed(safe_stderr.splitlines()) if line.strip()),
            "child exited without diagnostic",
        )
        error_type = failure_line.split(":", 1)[0].split("(", 1)[0]
        missing_module = re.search(r"No module named '([A-Za-z0-9_.]+)'", failure_line)
        detail = f", missing={missing_module.group(1)}" if missing_module else ""
        frames = re.findall(r'File "([^"\\]+)", line (\d+)', safe_stderr)
        if frames:
            detail += ", stack=" + "/".join(
                f"{Path(path).name}:{line}" for path, line in frames[-4:]
            )
        tail = " | ".join(line.strip() for line in safe_stderr.splitlines()[-4:])
        if result.stdout:
            tail += " | imports=" + ",".join(result.stdout.splitlines()[:5])
        raise AssertionError(
            f"lazy-import subprocess scenario failed ({error_type}{detail}): {tail}"
        )


def main() -> None:
    _run_child(r'''
from concurrent.futures import ThreadPoolExecutor

from app import excel_generator
xlsx = excel_generator.build_formula_workbook({}, [], [], {})
assert xlsx.startswith(b"PK")
assert "openpyxl" in sys.modules
assert "pypdf" not in sys.modules

with ThreadPoolExecutor(max_workers=2) as pool:
    first_pdfs = list(pool.map(
        lambda _: bab2_pdf.render_html_to_pdf("<p>Lazy PDF probe</p>"), range(2)
    ))
assert all(pdf and pdf.startswith(b"%PDF") for pdf in first_pdfs)
pdf = first_pdfs[0]
assert "pypdf" in sys.modules

assert bab2_pdf.read_pdf_pages(pdf, "first PDF")
assert "pypdf" in sys.modules
assert bab2_pdf.read_pdf_pages(pdf, "repeated PDF")

with ThreadPoolExecutor(max_workers=2) as pool:
    results = list(pool.map(
        lambda _: bab2_pdf.compose_material_page("Probe", [("Document", pdf)]),
        range(2),
    ))
assert all(result and result.startswith(b"%PDF") for result in results)
''')

    _run_child(r'''
import builtins

original_import = builtins.__import__
def reject_pypdf(name, *args, **kwargs):
    if name == "pypdf" or name.startswith("pypdf."):
        raise ModuleNotFoundError("blocked for lazy import test")
    return original_import(name, *args, **kwargs)

builtins.__import__ = reject_pypdf
try:
    bab2_pdf.compose_material_page("Probe", [])
except ModuleNotFoundError:
    pass
else:
    raise AssertionError("first PDF use must surface a pypdf import failure")
''')
    print("[OK] lazy PDF imports defer, repeat, run concurrently, and expose import failures")


if __name__ == "__main__":
    main()
