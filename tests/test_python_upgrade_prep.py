"""Pure-local coverage for timing, staging preflight and benchmark reporting."""

import asyncio
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
import httpx

from app.request_timing import RequestTimingMiddleware
from app.staging_preflight import STAGING_HOST
from scripts import run_render_staging
from scripts.benchmark_python_upgrade import measure_pdf, summarize


class RequestTimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_streaming_preserves_headers_body_and_route_template(self):
        app = FastAPI()
        app.add_middleware(RequestTimingMiddleware)

        @app.get("/pdf/{document_id}")
        async def stream():
            async def chunks():
                yield b"%PDF-"
                await asyncio.sleep(0)
                yield b"document"

            return StreamingResponse(chunks(), media_type="application/pdf", headers={"Server-Timing": "db;dur=1"})

        async def asgi_24(scope, receive, send):
            scope["asgi"]["spec_version"] = "2.4"
            await app(scope, receive, send)

        transport = httpx.ASGITransport(app=asgi_24)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with self.assertLogs("uvicorn.error.timing", level="INFO") as logs:
                response = await asyncio.wait_for(client.get("/pdf/private-id?token=private-query"), timeout=5)
                missing = await asyncio.wait_for(client.get("/private-path"), timeout=5)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"%PDF-document")
        self.assertEqual(response.headers.get_list("server-timing")[0], "db;dur=1")
        self.assertRegex(response.headers.get_list("server-timing")[1], r"^app;dur=\d+\.\d{2}$")
        self.assertEqual(missing.status_code, 404)
        self.assertIn("route=/pdf/{document_id} status=200", logs.output[0])
        self.assertIn("route=unmatched status=404", logs.output[1])
        self.assertNotIn("private-", "\n".join(logs.output))


class RenderLauncherTests(unittest.TestCase):
    env = {
        "DIP_APP_ENV": "staging",
        "SUPABASE_URL": f"https://{STAGING_HOST}",
        "SUPABASE_KEY": "dummy-anon",
        "SUPABASE_SERVICE_ROLE_KEY": "dummy-service",
        "STORAGE_BACKEND": "dual",
        "R2_ACCOUNT_ID": "dummy-account",
        "R2_ACCESS_KEY_ID": "dummy-id",
        "R2_SECRET_ACCESS_KEY": "dummy-secret",
        "R2_PUBLIC_BASES": "{}",
        "R2_BUCKET_SUFFIX": "-stg",
        "PORT": "10000",
        "WEB_CONCURRENCY": "4",
    }

    def test_preflight_rejects_invalid_config_before_server_creation(self):
        for invalid in (
            {"DIP_APP_ENV": "production"},
            {"SUPABASE_URL": "https://wrong.supabase.co"},
            {"R2_BUCKET_SUFFIX": "-other"},
            {"STORAGE_BACKEND": "other"},
            {"PORT": "65536"},
        ):
            with self.subTest(invalid=invalid), patch.dict(os.environ, self.env | invalid, clear=True):
                with patch("uvicorn.Config") as config, self.assertRaises(RuntimeError):
                    run_render_staging.main()
                config.assert_not_called()

    def test_staging_environment_runs_one_worker_on_render_port(self):
        def run(server):
            self.assertEqual(server.config.app, "app.main:app")
            self.assertEqual(server.config.host, "0.0.0.0")
            self.assertEqual(server.config.port, 10000)
            self.assertEqual(server.config.workers, 1)
            server.started = True

        cwd = os.getcwd()
        with TemporaryDirectory() as temp, patch.dict(os.environ, self.env, clear=True):
            try:
                os.chdir(temp)
                with patch("uvicorn.Server.run", autospec=True, side_effect=run) as start:
                    run_render_staging.main()
                start.assert_called_once()
            finally:
                os.chdir(cwd)


class BenchmarkTests(unittest.TestCase):
    def test_summary_omits_p95_for_five_restarts(self):
        summary = summarize({"startup_ms": list(range(1, 6)), "warm_pdf_ms": list(range(1, 21))})
        self.assertEqual(summary["startup_ms"], {"count": 5, "median": 3, "min": 1, "max": 5})
        self.assertEqual(summary["warm_pdf_ms"]["p95"], 19)

    def test_redirect_and_html_are_not_counted_as_pdf(self):
        for response in (
            httpx.Response(303, headers={"Location": "https://example.invalid/login"}),
            httpx.Response(200, text="login"),
        ):
            transport = httpx.MockTransport(lambda request: response)
            with httpx.Client(transport=transport, base_url="http://test") as client:
                with self.assertRaisesRegex(RuntimeError, "bukan PDF"):
                    measure_pdf(client, "fixture")


if __name__ == "__main__":
    unittest.main()
