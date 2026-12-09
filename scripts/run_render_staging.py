"""Start the Render staging service using its process environment."""

import os
from pathlib import Path
import platform
import sys
from time import perf_counter


def main():
    started = perf_counter()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.staging_preflight import validate_effective_env

    validate_effective_env(os.environ, caller="render-staging")
    if os.environ["R2_BUCKET_SUFFIX"] != "-stg":
        raise RuntimeError("[render-staging] R2_BUCKET_SUFFIX harus -stg.")
    if os.environ["STORAGE_BACKEND"] not in {"supabase", "dual", "r2"}:
        raise RuntimeError("[render-staging] STORAGE_BACKEND tidak valid.")
    if Path(".env.staging").exists():
        raise RuntimeError("[render-staging] Gunakan konfigurasi dari environment Render.")
    try:
        port = int(os.environ.get("PORT", ""))
    except ValueError:
        raise RuntimeError("[render-staging] PORT tidak valid.") from None
    if not 1 <= port <= 65535:
        raise RuntimeError("[render-staging] PORT di luar rentang.")

    import uvicorn

    print(f"STAGING PREFLIGHT PASS python={platform.python_version()}", flush=True)

    class StagingServer(uvicorn.Server):
        async def startup(self, sockets=None):
            import resource

            await super().startup(sockets=sockets)
            if self.started:
                peak_rss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                print(
                    f"STAGING SERVER READY startup_ms={(perf_counter() - started) * 1000:.2f} "
                    f"peak_rss_kib={peak_rss_kib}",
                    flush=True,
                )

    config = uvicorn.Config("app.main:app", host="0.0.0.0", port=port, workers=1)
    server = StagingServer(config)
    server.run()
    if not server.started:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
