"""
Lightweight, sandboxed LaTeX Compilation Microservice for Vitae Resume Studio.

Designed for 512 MB RAM / 2 vCPU VPS instances (no Docker):
- Uses native TeX Live `pdflatex` (100% compatible with moderncv & Vitae templates)
- Bounded FIFO queue (MAX_CONCURRENT_COMPILES + MAX_WAITING_REQUESTS) with 503 backpressure
- SHA-256 in-flight request coalescing + small LRU cache
- Constant-time shared secret authentication (X-Compiler-Secret)
- Strict LaTeX sandboxing (-no-shell-escape, openin_any=p, openout_any=p)
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import hmac
import io
import os
import shutil
import tarfile
import tempfile
import time
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Response

COMPILER_SECRET = os.environ.get("LATEX_COMPILER_SECRET", "").strip()
ALLOW_INSECURE_LOCAL = os.environ.get("ALLOW_INSECURE_LOCAL", "0") == "1"

MAX_CONCURRENT_COMPILES = max(1, int(os.environ.get("MAX_CONCURRENT_COMPILES", "2")))
MAX_WAITING_REQUESTS = max(1, int(os.environ.get("MAX_WAITING_REQUESTS", "8")))
QUEUE_WAIT_TIMEOUT_S = float(os.environ.get("QUEUE_WAIT_TIMEOUT_S", "10.0"))
COMPILE_TIMEOUT_S = float(os.environ.get("COMPILE_TIMEOUT_S", "15.0"))
MAX_CACHE_ENTRIES = max(0, int(os.environ.get("MAX_CACHE_ENTRIES", "20")))
MAX_CACHE_PDF_BYTES = 2 * 1024 * 1024
MAX_LATEX_BYTES = int(os.environ.get("MAX_LATEX_BYTES", str(512 * 1024)))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(2 * 1024 * 1024)))

DEFAULT_TEMP_ROOT = "/dev/shm/vitae-tex" if os.path.isdir("/dev/shm") else os.path.join(tempfile.gettempdir(), "vitae-tex")
TEMP_ROOT = os.environ.get("TEMP_ROOT", DEFAULT_TEMP_ROOT)
os.makedirs(TEMP_ROOT, exist_ok=True)

app = FastAPI(title="vitae-latex-compiler", docs_url=None, redoc_url=None, openapi_url=None)

compile_semaphore = asyncio.Semaphore(MAX_CONCURRENT_COMPILES)
active_compiles = 0
waiting_requests = 0

in_flight: dict[str, asyncio.Future[bytes]] = {}
pdf_cache: OrderedDict[str, bytes] = OrderedDict()


class CompileSyntaxError(Exception):
    def __init__(self, log: str):
        super().__init__(log)
        self.log = log


class CompileTimeoutError(Exception):
    pass


def _verify_secret(request: Request) -> None:
    if not COMPILER_SECRET:
        if ALLOW_INSECURE_LOCAL:
            return
        raise HTTPException(status_code=503, detail="Compiler secret is not configured.")

    provided = request.headers.get("x-compiler-secret", "")
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), COMPILER_SECRET.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _get_cached_pdf(latex_hash: str) -> Optional[bytes]:
    buf = pdf_cache.get(latex_hash)
    if buf is not None:
        pdf_cache.move_to_end(latex_hash)
    return buf


def _set_cached_pdf(latex_hash: str, pdf_bytes: bytes) -> None:
    if MAX_CACHE_ENTRIES <= 0 or len(pdf_bytes) > MAX_CACHE_PDF_BYTES:
        return
    pdf_cache[latex_hash] = pdf_bytes
    pdf_cache.move_to_end(latex_hash)
    while len(pdf_cache) > MAX_CACHE_ENTRIES:
        pdf_cache.popitem(last=False)


def _extract_tex_from_tar_bytes(raw: bytes, target: str = "main.tex") -> Optional[str]:
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
            fallback_tex: Optional[str] = None
            for member in tf.getmembers():
                if not member.isfile() or member.size > MAX_LATEX_BYTES:
                    continue
                name = os.path.basename(member.name)
                if name == target or name.endswith(".tex"):
                    f = tf.extractfile(member)
                    if f is None:
                        continue
                    text = f.read(MAX_LATEX_BYTES + 1).decode("utf-8", errors="replace")
                    if name == target:
                        return text
                    if fallback_tex is None:
                        fallback_tex = text
            return fallback_tex
    except tarfile.TarError:
        return None


async def _extract_latex_source(request: Request, target: str = "main.tex") -> str:
    content_type = (request.headers.get("content-type") or "").lower()
    raw_payload: Optional[bytes] = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file") or form.get("tex")
        if upload is None:
            # Check first UploadFile-like entry in form
            for value in form.values():
                if hasattr(value, "read"):
                    upload = value
                    break
        if upload is None:
            raise HTTPException(status_code=400, detail="Missing file field in multipart payload.")
        if isinstance(upload, str):
            raw_payload = upload.encode("utf-8")
        else:
            raw_payload = await upload.read(MAX_UPLOAD_BYTES + 1)
    else:
        raw_payload = await request.body()

    if not raw_payload:
        raise HTTPException(status_code=400, detail="Empty request payload.")
    if len(raw_payload) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Payload exceeds maximum upload limit.")

    tex_source = _extract_tex_from_tar_bytes(raw_payload, target=target)
    if tex_source is None:
        tex_source = raw_payload.decode("utf-8", errors="replace")

    if len(tex_source.encode("utf-8")) > MAX_LATEX_BYTES:
        raise HTTPException(status_code=400, detail="LaTeX source exceeds maximum length.")
    if "\\documentclass" not in tex_source:
        raise HTTPException(status_code=400, detail="Missing or invalid LaTeX document (\\documentclass required).")

    return tex_source


async def _run_pdflatex(latex_source: str) -> bytes:
    job_dir = tempfile.mkdtemp(prefix="job_", dir=TEMP_ROOT)
    tex_path = os.path.join(job_dir, "main.tex")
    pdf_path = os.path.join(job_dir, "main.pdf")
    log_path = os.path.join(job_dir, "main.log")

    try:
        with open(tex_path, "w", encoding="utf-8") as f:
            f.write(latex_source)

        env = os.environ.copy()
        # Prevent reading/writing files outside the isolated job directory
        env["openin_any"] = "p"
        env["openout_any"] = "p"

        proc = await asyncio.create_subprocess_exec(
            "pdflatex",
            "-no-shell-escape",
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-output-directory",
            job_dir,
            tex_path,
            cwd=job_dir,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=COMPILE_TIMEOUT_S)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            raise CompileTimeoutError("pdflatex timed out")

        if proc.returncode != 0 or not os.path.exists(pdf_path):
            log_text = ""
            if os.path.exists(log_path):
                with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
                    log_text = lf.read()
            if not log_text:
                log_text = (stderr_b or b"").decode("utf-8", errors="replace") or (stdout_b or b"").decode("utf-8", errors="replace")
            raise CompileSyntaxError(log_text[-3500:] if len(log_text) > 3500 else log_text)

        with open(pdf_path, "rb") as pf:
            pdf_bytes = pf.read()

        if not pdf_bytes.startswith(b"%PDF-"):
            raise CompileSyntaxError("Compiler produced an invalid PDF file.")

        return pdf_bytes
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


async def _compile_with_queue(latex_source: str) -> tuple[bytes, int, str]:
    global active_compiles, waiting_requests

    latex_hash = hashlib.sha256(latex_source.strip().encode("utf-8")).hexdigest()

    cached = _get_cached_pdf(latex_hash)
    if cached is not None:
        return cached, 0, "HIT"

    existing = in_flight.get(latex_hash)
    if existing is not None:
        start = time.monotonic()
        pdf_bytes = await asyncio.shield(existing)
        return pdf_bytes, int((time.monotonic() - start) * 1000), "HIT-INFLIGHT"

    if waiting_requests >= MAX_WAITING_REQUESTS:
        raise HTTPException(
            status_code=503,
            detail="Compiler queue is full. Please retry or use fallback.",
            headers={"Retry-After": "2"},
        )

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[bytes] = loop.create_future()
    in_flight[latex_hash] = fut

    acquired = False
    waiting_requests += 1
    try:
        try:
            await asyncio.wait_for(compile_semaphore.acquire(), timeout=QUEUE_WAIT_TIMEOUT_S)
            acquired = True
        except asyncio.TimeoutError:
            raise HTTPException(
                status_code=503,
                detail="Compiler queue wait timeout exceeded.",
                headers={"Retry-After": "2"},
            )
        finally:
            waiting_requests -= 1

        active_compiles += 1
        start = time.monotonic()
        pdf_bytes = await _run_pdflatex(latex_source)
        duration_ms = int((time.monotonic() - start) * 1000)

        _set_cached_pdf(latex_hash, pdf_bytes)
        if not fut.done():
            fut.set_result(pdf_bytes)
        return pdf_bytes, duration_ms, "MISS"
    except Exception as exc:
        if not fut.done():
            fut.set_exception(exc)
        raise
    finally:
        if acquired:
            active_compiles -= 1
            compile_semaphore.release()
        in_flight.pop(latex_hash, None)


def _pdf_response(pdf_bytes: bytes, duration_ms: int, cache_status: str) -> Response:
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'inline; filename="resume.pdf"',
            "X-Compile-Duration-Ms": str(duration_ms),
            "X-Compile-Cache": cache_status,
        },
    )


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "service": "vitae-latex-compiler",
        "engine": "pdflatex",
        "activeCompiles": active_compiles,
        "waitingRequests": waiting_requests,
        "maxConcurrent": MAX_CONCURRENT_COMPILES,
        "maxWaiting": MAX_WAITING_REQUESTS,
        "cachedPdfs": len(pdf_cache),
    }


@app.post("/data")
async def compile_data(request: Request, target: str = "main.tex") -> Response:
    _verify_secret(request)
    latex_source = await _extract_latex_source(request, target=os.path.basename(target) or "main.tex")
    try:
        pdf_bytes, duration_ms, cache_status = await _compile_with_queue(latex_source)
        return _pdf_response(pdf_bytes, duration_ms, cache_status)
    except CompileSyntaxError as exc:
        return Response(content=exc.log or "LaTeX compilation failed.", status_code=422, media_type="text/plain")
    except CompileTimeoutError as exc:
        return Response(content=str(exc), status_code=504, media_type="text/plain")


@app.post("/compile")
async def compile_raw(request: Request) -> Response:
    _verify_secret(request)
    latex_source = await _extract_latex_source(request)
    try:
        pdf_bytes, duration_ms, cache_status = await _compile_with_queue(latex_source)
        return _pdf_response(pdf_bytes, duration_ms, cache_status)
    except CompileSyntaxError as exc:
        return Response(content=exc.log or "LaTeX compilation failed.", status_code=422, media_type="text/plain")
    except CompileTimeoutError as exc:
        return Response(content=str(exc), status_code=504, media_type="text/plain")
