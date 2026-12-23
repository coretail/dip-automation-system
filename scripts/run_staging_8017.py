"""Peluncur staging: 127.0.0.1:8017, tanpa auto-reload. Single-source file.

1. Tolak shell berpengotor DIP_APP_ENV/SUPABASE_*.
2. Parse .env.staging satu-satunya sumber.
3. Validasi file (hostname eksak + binding key terbatas) sebelum ekspor.
4. Ekspor sekaligus, re-validasi env efektif.
5. Baru exec uvicorn. Tanpa impor app.* sebelum lolos. Tanpa cetak secret.
Batas: lihat LIMITS di app.staging_preflight (tanpa bukti key valid live).
"""
import os
import sys
import logging

HOST = "127.0.0.1"
PORT = 8017
DOTENV_PATH = ".env.staging"


def configure_staging_logging(stream=None):
    """Send application warnings (including object-store signals) to stdout.

    Staging operators capture stdout as the canonical log stream. Uvicorn's
    built-in logging config otherwise leaves propagated app loggers on its
    separate stderr stream, so a stdout-only --log file could miss them.
    """
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=stream or sys.stdout,
        force=True,
    )
EXPORT_KEYS = (
    "DIP_APP_ENV",
    "SUPABASE_URL",
    "SUPABASE_KEY",
    "SUPABASE_SERVICE_ROLE_KEY",
    "GEMINI_API_KEY",
    "STORAGE_BACKEND",
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_PUBLIC_BASES",
    "R2_BUCKET_SUFFIX",
)


def main():
    sys.path.insert(0, os.getcwd())
    from app.staging_preflight import parse_dotenv_file, validate_staging_file, validate_effective_env, check_shell_clean
    check_shell_clean(os.environ, caller="launcher-shell")
    file_vals = parse_dotenv_file(DOTENV_PATH)
    validate_staging_file(file_vals, caller="launcher-file")
    for k in EXPORT_KEYS:
        v = (file_vals.get(k) or "").strip()
        if v != "":
            os.environ[k] = v
    validate_effective_env(os.environ, caller="launcher-effective")
    print("STAGING PREFLIGHT PASS (ref tersanitasi, tanpa secret)", flush=True)
    configure_staging_logging()
    import uvicorn
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False, log_config=None)


if __name__ == "__main__":
    main()
