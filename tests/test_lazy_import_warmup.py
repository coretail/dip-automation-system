"""Pure-local checks for the non-blocking document import warm-up."""

import threading
import time
import builtins
import asyncio
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import lazy_import_warmup


class LazyImportWarmupTests(unittest.TestCase):
    def test_startup_does_not_wait_for_imports(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked_warmup():
            entered.set()
            release.wait(2)

        with patch.object(lazy_import_warmup, "_warm_document_imports", blocked_warmup):
            started = time.perf_counter()
            worker = lazy_import_warmup.start_document_import_warmup()
            elapsed = time.perf_counter() - started
            self.assertTrue(entered.wait(1))
            self.assertLess(elapsed, 0.5)
            self.assertTrue(worker.daemon)
            release.set()
            worker.join(1)

    def test_warmup_import_failure_is_contained(self):
        original_import = builtins.__import__

        def reject_openpyxl(name, *args, **kwargs):
            if name == "openpyxl":
                raise ImportError("simulated delayed import failure")
            return original_import(name, *args, **kwargs)

        with self.assertLogs(lazy_import_warmup.logger, level="ERROR") as logs:
            with patch("builtins.__import__", reject_openpyxl):
                worker = lazy_import_warmup.start_document_import_warmup()
                worker.join(1)
                self.assertFalse(worker.is_alive())
        self.assertIn("Optional document-library warm-up failed", logs.output[0])

    def test_warmup_success_loads_all_libraries(self):
        worker = lazy_import_warmup.start_document_import_warmup()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertIn("openpyxl", sys.modules)
        self.assertIn("pypdf", sys.modules)
        self.assertIn("xhtml2pdf", sys.modules)
        # Import profiling shows xhtml2pdf pulls its pyHanko signing stack too.
        self.assertIn("pyhanko", sys.modules)

    def test_thread_start_failure_is_logged_and_contained(self):
        with self.assertLogs(lazy_import_warmup.logger, level="ERROR") as logs:
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
                worker = lazy_import_warmup.start_document_import_warmup()
        self.assertIn("Could not start optional document-library warm-up", logs.output[0])
        self.assertFalse(worker.is_alive())

    def test_application_startup_hook_starts_warmup(self):
        from app import env_guard

        env_guard.find_dotenv_files = lambda: []
        from app.main import app

        hook = next(fn for fn in app.router.on_startup if fn.__name__ == "_on_startup_quiet_access_log")
        with patch("app.lazy_import_warmup.start_document_import_warmup") as start:
            asyncio.run(hook())
        start.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
