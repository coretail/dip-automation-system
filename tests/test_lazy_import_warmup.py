"""Pure-local checks for the non-blocking document import warm-up."""

import threading
import time
import builtins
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

        with patch("builtins.__import__", reject_openpyxl):
            worker = lazy_import_warmup.start_document_import_warmup()
            worker.join(1)
            self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
