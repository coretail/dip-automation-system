"""Pure-local tests untuk app.offload.offload_blocking dan penjaga regresinya.

Dua hal diuji:
1. Perilaku dekorator: berjalan di thread pekerja, tidak memblokir event loop,
   menjaga signature (untuk FastAPI) dan contextvars, serta meneruskan exception.
2. Penjaga statis: tidak boleh ada ``async def`` di ``app/`` yang memanggil
   Supabase/object_store secara langsung TANPA satu pun ``await`` (itu memblokir
   event loop). Handler seperti itu harus ``def`` + ``@offload_blocking``.
"""
from __future__ import annotations

import ast
import asyncio
import contextvars
import inspect
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import Depends, FastAPI, HTTPException, Query  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.offload import offload_blocking  # noqa: E402

_BLOCKING_MARKERS = ("supabase.table", "supabase.rpc", "supabase.storage", "object_store.")


def test_result_is_coroutine_function_and_keeps_signature():
    def handler(a: int, b: str = "x", *, c: bool = False):
        return a

    wrapped = offload_blocking(handler)
    assert inspect.iscoroutinefunction(wrapped)
    assert wrapped.__name__ == "handler"
    assert inspect.signature(wrapped) == inspect.signature(handler)
    assert asyncio.run(wrapped(7, c=True)) == 7


def test_runs_in_worker_thread_not_event_loop_thread():
    def handler():
        return threading.get_ident()

    async def main():
        return threading.get_ident(), await offload_blocking(handler)()

    loop_thread, handler_thread = asyncio.run(main())
    assert loop_thread != handler_thread


def test_does_not_block_event_loop_and_runs_concurrently():
    delay = 0.3

    def slow():
        time.sleep(delay)
        return "done"

    wrapped = offload_blocking(slow)

    async def main():
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.02)

        t = asyncio.create_task(ticker())
        start = time.perf_counter()
        results = await asyncio.gather(*(wrapped() for _ in range(5)))
        elapsed = time.perf_counter() - start
        stop = True
        await t
        return results, elapsed, ticks

    results, elapsed, ticks = asyncio.run(main())
    assert results == ["done"] * 5
    # Event loop tetap hidup selama handler tidur (bila diblokir, ticks ~ 1).
    assert ticks >= 5, f"event loop terblokir: ticks={ticks}"
    # 5 x 0.3s berurutan = 1.5s; paralel di threadpool jauh di bawah itu.
    assert elapsed < delay * 3, f"tidak paralel: elapsed={elapsed:.2f}s"


def test_contextvars_propagate_into_worker_thread():
    var = contextvars.ContextVar("request_id", default="none")

    def handler():
        return var.get()

    async def main():
        var.set("req-123")
        return await offload_blocking(handler)()

    assert asyncio.run(main()) == "req-123"


def test_exceptions_propagate_unchanged():
    def handler():
        raise HTTPException(status_code=403, detail="ditolak")

    async def main():
        try:
            await offload_blocking(handler)()
        except HTTPException as exc:
            return exc.status_code, exc.detail
        return None

    assert asyncio.run(main()) == (403, "ditolak")


def test_rejects_async_function():
    async def already_async():
        return 1

    try:
        offload_blocking(already_async)
    except TypeError:
        return
    raise AssertionError("offload_blocking harus menolak async def")


def test_fastapi_resolves_params_and_dependencies_through_wrapper():
    app = FastAPI()

    @offload_blocking
    def current_user():
        return {"name": "fifo", "thread": threading.get_ident()}

    @app.get("/echo")
    @offload_blocking
    def echo(q: int = Query(...), user: dict = Depends(current_user)):
        if q < 0:
            raise HTTPException(status_code=400, detail="negatif")
        return {"q": q, "user": user["name"], "thread": threading.get_ident()}

    client = TestClient(app)
    ok = client.get("/echo", params={"q": 5})
    assert ok.status_code == 200
    assert ok.json()["q"] == 5 and ok.json()["user"] == "fifo"
    assert client.get("/echo", params={"q": -1}).status_code == 400
    assert client.get("/echo", params={"q": "bukan-angka"}).status_code == 422
    assert "q" in client.get("/openapi.json").json()["paths"]["/echo"]["get"]["parameters"][0]["name"]


def _async_defs_with_direct_blocking_calls():
    offenders = []
    for path in sorted((ROOT / "app").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            has_await = any(
                isinstance(n, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for n in ast.walk(node)
            )
            if has_await:
                continue
            body = ast.unparse(node)
            if any(marker in body for marker in _BLOCKING_MARKERS):
                offenders.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno} {node.name}")
    return offenders


def test_no_async_def_calls_blocking_io_without_any_await():
    offenders = _async_defs_with_direct_blocking_calls()
    assert not offenders, (
        "async def memanggil Supabase/object_store tanpa await (memblokir event loop); "
        "ubah jadi def + @offload_blocking:\n  " + "\n  ".join(offenders)
    )


if __name__ == "__main__":
    test_result_is_coroutine_function_and_keeps_signature()
    test_runs_in_worker_thread_not_event_loop_thread()
    test_does_not_block_event_loop_and_runs_concurrently()
    test_contextvars_propagate_into_worker_thread()
    test_exceptions_propagate_unchanged()
    test_rejects_async_function()
    test_fastapi_resolves_params_and_dependencies_through_wrapper()
    test_no_async_def_calls_blocking_io_without_any_await()
    print("All offload tests passed.")
