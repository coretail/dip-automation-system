"""Jalankan fungsi sinkron (blocking) di threadpool, bukan di event loop.

Klien Supabase (httpx sinkron) dan ``object_store`` bersifat blocking. Bila
dipanggil langsung dari ``async def`` tanpa ``await``, satu request yang menunggu
database/storage menahan SEMUA request lain di proses yang sama.

``offload_blocking`` dipakai pada handler/helper yang badannya sinkron murni
(tanpa ``await``). Fungsi ditulis sebagai ``def`` biasa; hasilnya tetap berupa
coroutine function sehingga:

* ``await fungsi(...)`` dari pemanggil lain tetap berjalan seperti sebelumnya,
* FastAPI memperlakukannya seperti handler async (signature dibaca lewat
  ``__wrapped__``), dan
* tes yang memanggil ``asyncio.run(handler(...))`` tidak perlu diubah.

``run_in_threadpool`` menyalin ``contextvars``, jadi context request tetap utuh
di dalam thread. Handler yang memang membutuhkan ``await`` (mis. membaca
``UploadFile``) tidak memakai dekorator ini; bungkus panggilan blocking-nya
dengan ``run_in_threadpool`` secara terpisah.
"""
from __future__ import annotations

import functools
import inspect

from starlette.concurrency import run_in_threadpool


def offload_blocking(fn):
    if inspect.iscoroutinefunction(fn):
        raise TypeError(
            f"offload_blocking hanya untuk fungsi sinkron; {fn.__qualname__} adalah async def"
        )

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        return await run_in_threadpool(fn, *args, **kwargs)

    return wrapper
