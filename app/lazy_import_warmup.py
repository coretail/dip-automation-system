"""Background warm-up for optional document libraries."""

import logging
from threading import Thread

logger = logging.getLogger(__name__)


def _warm_document_imports() -> None:
    try:
        import openpyxl  # noqa: F401
        import pypdf  # noqa: F401
        from xhtml2pdf import pisa  # noqa: F401
    except Exception:
        logger.exception("Optional document-library warm-up failed")


def start_document_import_warmup() -> Thread:
    """Start optional imports without delaying ASGI startup."""
    worker = Thread(
        target=_warm_document_imports,
        name="document-import-warmup",
        daemon=True,
    )
    worker.start()
    return worker
