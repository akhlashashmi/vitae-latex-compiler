"""
Lightweight, sandboxed LaTeX Compilation Microservice for Vitae Resume Studio.

Designed for 512 MB RAM / 2 vCPU VPS instances (no Docker):
- Uses native TeX Live `pdflatex` (100% compatible with moderncv & Vitae templates)
- Automatic 2-pass compilation when cross-references/page counts require a rerun
- Bounded FIFO queue (MAX_CONCURRENT_COMPILES + MAX_WAITING_REQUESTS) with 503 backpressure
- SHA-256 in-flight request coalescing decoupled from leader disconnects + bounded LRU cache
- Constant-time shared secret authentication (X-Compiler-Secret)
- Strict LaTeX sandboxing (-no-shell-escape, openin_any=p, openout_any=p, sanitized env, rlimits)
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import hmac
import io
import json
import logging
import math
import os
import shutil
import signal
import tarfile
import tempfile
import time
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

try:
    import resource
except ImportError:  # pragma: no cover - non-POSIX fallback
    resource = None  # type: ignore[assignment]

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("vitae-latex-compiler")

COMPILER_SECRET = os.environ.get("LATEX_COMPILER_SECRET", "").strip()
ALLOW_INSECURE_LOCAL = os.environ.get("ALLOW_INSECURE_LOCAL", "0") == "1"

MAX_CONCURRENT_COMPILES = max(1, int(os.environ.get("MAX_CONCURRENT_COMPILES", "1")))
MAX_WAITING_REQUESTS = max(1, int(os.environ.get("MAX_WAITING_REQUESTS", "12")))
QUEUE_WAIT_TIMEOUT_S = float(os.environ.get("QUEUE_WAIT_TIMEOUT_S", "22.0"))
COMPILE_TIMEOUT_S = float(os.environ.get("COMPILE_TIMEOUT_S", "25.0"))
MAX_COMPILE_PASSES = max(1, min(3, int(os.environ.get("MAX_COMPILE_PASSES", "2"))))
MAX_CACHE_ENTRIES = max(0, int(os.environ.get("MAX_CACHE_ENTRIES", "30")))
MAX_CACHE_PDF_BYTES = int(os.environ.get("MAX_CACHE_PDF_BYTES", str(2 * 1024 * 1024)))
MAX_CACHE_TOTAL_BYTES = int(os.environ.get("MAX_CACHE_TOTAL_BYTES", str(16 * 1024 * 1024)))
MAX_PDF_BYTES = int(os.environ.get("MAX_PDF_BYTES", str(10 * 1024 * 1024)))
MAX_LATEX_BYTES = int(os.environ.get("MAX_LATEX_BYTES", str(512 * 1024)))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(2 * 1024 * 1024)))
MAX_TAR_ENTRIES = 100
MAX_LOG_TAIL_BYTES = 3500
MAX_RERUN_SCAN_BYTES = 64 * 1024
MAX_SUBPROCESS_FSIZE_BYTES = int(
    os.environ.get("MAX_SUBPROCESS_FSIZE_BYTES", str(32 * 1024 * 1024))
)
SUBPROCESS_NOFILE_LIMIT = 256
STREAM_CHUNK_BYTES = 64 * 1024

RERUN_MARKERS = (
    "Rerun to get",
    "Label(s) may have changed",
    "Table widths have changed",
    "Rerun LaTeX",
)

# Use disk-backed temp dir (/tmp/vitae-tex, isolated via systemd PrivateTmp)
# rather than /dev/shm so temporary TeX artifacts never consume 512 MB RAM.
DEFAULT_TEMP_ROOT = os.path.join(tempfile.gettempdir(), "vitae-tex")
TEMP_ROOT = os.environ.get("TEMP_ROOT", DEFAULT_TEMP_ROOT)
os.makedirs(TEMP_ROOT, exist_ok=True)


@dataclass
class _InFlightJob:
    task: asyncio.Task[tuple[bytes, int]]
    waiters: int = 0


compile_semaphore = asyncio.Semaphore(MAX_CONCURRENT_COMPILES)
active_compiles = 0
waiting_requests = 0

in_flight: dict[str, _InFlightJob] = {}
pdf_cache: OrderedDict[str, bytes] = OrderedDict()
pdf_cache_bytes = 0
active_procs: set[asyncio.subprocess.Process] = set()


class CompileSyntaxError(Exception):
    def __init__(self, log: str):
        super().__init__(log)
        self.log = log


class CompileTimeoutError(Exception):
    pass


class CompilerUnavailableError(Exception):
    pass


def _log_event(level: str, event: str, **fields: object) -> None:
    payload = {"level": level, "event": event, **fields}
    msg = json.dumps(payload, default=str)
    if level == "error":
        logger.error(msg)
    elif level == "warn":
        logger.warning(msg)
    else:
        logger.info(msg)


def _cleanup_stale_job_dirs(root: str) -> int:
    removed = 0
    if not os.path.isdir(root):
        return 0
    try:
        for entry in os.scandir(root):
            if entry.is_dir(follow_symlinks=False) and entry.name.startswith("job_"):
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += 1
    except OSError:
        return removed
    return removed


async def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        return
    except PermissionError:
        try:
            proc.kill()
        except ProcessLookupError:
            return
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except (asyncio.TimeoutError, ProcessLookupError):
        pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    os.makedirs(TEMP_ROOT, exist_ok=True)
    cleaned = _cleanup_stale_job_dirs(TEMP_ROOT)
    _log_event(
        "info",
        "service_start",
        tempRoot=TEMP_ROOT,
        staleJobsCleaned=cleaned,
        pdflatexAvailable=bool(shutil.which("pdflatex")),
        maxConcurrent=MAX_CONCURRENT_COMPILES,
        maxWaiting=MAX_WAITING_REQUESTS,
    )
    try:
        yield
    finally:
        for job in list(in_flight.values()):
            if not job.task.done():
                job.task.cancel()
        if active_procs:
            await asyncio.gather(
                *(_kill_process_group(proc) for proc in list(active_procs)),
                return_exceptions=True,
            )
            active_procs.clear()
        _cleanup_stale_job_dirs(TEMP_ROOT)
        _log_event("info", "service_stop")


app = FastAPI(
    title="vitae-latex-compiler",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


def _verify_secret(request: Request) -> None:
    if not COMPILER_SECRET:
        if ALLOW_INSECURE_LOCAL:
            return
        raise HTTPException(status_code=503, detail="Compiler secret is not configured.")

    provided = request.headers.get("x-compiler-secret", "")
    if not provided or not hmac.compare_digest(
        provided.encode("utf-8"), COMPILER_SECRET.encode("utf-8")
    ):
        _log_event("warn", "unauthorized_request", path=request.url.path)
        raise HTTPException(status_code=401, detail="Unauthorized")


def _get_cached_pdf(latex_hash: str) -> Optional[bytes]:
    buf = pdf_cache.get(latex_hash)
    if buf is not None:
        pdf_cache.move_to_end(latex_hash)
    return buf


def _set_cached_pdf(latex_hash: str, pdf_bytes: bytes) -> None:
    global pdf_cache_bytes
    if MAX_CACHE_ENTRIES <= 0 or len(pdf_bytes) > MAX_CACHE_PDF_BYTES:
        return
    if latex_hash in pdf_cache:
        pdf_cache_bytes -= len(pdf_cache[latex_hash])
    pdf_cache[latex_hash] = pdf_bytes
    pdf_cache_bytes += len(pdf_bytes)
    pdf_cache.move_to_end(latex_hash)
    while len(pdf_cache) > MAX_CACHE_ENTRIES or (
        pdf_cache_bytes > MAX_CACHE_TOTAL_BYTES and len(pdf_cache) > 1
    ):
        _, evicted = pdf_cache.popitem(last=False)
        pdf_cache_bytes -= len(evicted)


def _extract_tex_from_tar_bytes(raw: bytes, target: str = "main.tex") -> Optional[str]:
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
            fallback_tex: Optional[str] = None
            total_read = 0
            # Stream members lazily so a tar bomb with huge header counts cannot OOM
            for idx, member in enumerate(tf):
                if idx >= MAX_TAR_ENTRIES:
                    break
                if not member.isfile() or member.size < 0 or member.size > MAX_LATEX_BYTES:
                    continue
                name = os.path.basename(member.name)
                if name == target or name.endswith(".tex"):
                    f = tf.extractfile(member)
                    if f is None:
                        continue
                    remaining = max(0, (MAX_LATEX_BYTES * 2) - total_read)
                    if remaining == 0:
                        break
                    chunk = f.read(min(MAX_LATEX_BYTES + 1, remaining))
                    total_read += len(chunk)
                    if len(chunk) > MAX_LATEX_BYTES:
                        continue
                    text = chunk.decode("utf-8", errors="replace")
                    if name == target:
                        return text
                    if fallback_tex is None:
                        fallback_tex = text
            return fallback_tex
    except (tarfile.TarError, EOFError, OSError):
        return None


async def _read_request_body_bounded(request: Request, max_bytes: int) -> bytes:
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(status_code=413, detail="Payload exceeds maximum upload limit.")
        buf.extend(chunk)
    return bytes(buf)


async def _read_upload_bounded(upload: object, max_bytes: int) -> bytes:
    buf = bytearray()
    try:
        while True:
            chunk = await upload.read(STREAM_CHUNK_BYTES)  # type: ignore[attr-defined]
            if not chunk:
                break
            if len(buf) + len(chunk) > max_bytes:
                raise HTTPException(status_code=413, detail="Payload exceeds maximum upload limit.")
            buf.extend(chunk)
    finally:
        close = getattr(upload, "close", None)
        if callable(close):
            res = close()
            if asyncio.iscoroutine(res):
                await res
    return bytes(buf)


async def _extract_latex_source(request: Request, target: str = "main.tex") -> str:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_UPLOAD_BYTES + 65_536:
                raise HTTPException(status_code=413, detail="Payload exceeds maximum upload limit.")
        except ValueError:
            pass

    content_type = (request.headers.get("content-type") or "").lower()
    raw_payload: Optional[bytes] = None

    if "multipart/form-data" in content_type:
        try:
            form = await request.form()
        except Exception:
            raise HTTPException(status_code=400, detail="Malformed multipart/form-data payload.")
        try:
            upload = form.get("file") or form.get("tex")
            if upload is None:
                for value in form.values():
                    if hasattr(value, "read"):
                        upload = value
                        break
            if upload is None:
                raise HTTPException(status_code=400, detail="Missing file field in multipart payload.")
            if isinstance(upload, str):
                raw_payload = upload.encode("utf-8")
            else:
                raw_payload = await _read_upload_bounded(upload, MAX_UPLOAD_BYTES)
        finally:
            await form.close()
    else:
        raw_payload = await _read_request_body_bounded(request, MAX_UPLOAD_BYTES)

    if not raw_payload:
        raise HTTPException(status_code=400, detail="Empty request payload.")
    if len(raw_payload) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Payload exceeds maximum upload limit.")

    tex_source = await asyncio.to_thread(_extract_tex_from_tar_bytes, raw_payload, target)
    if tex_source is None:
        tex_source = raw_payload.decode("utf-8", errors="replace")

    if len(tex_source.encode("utf-8")) > MAX_LATEX_BYTES:
        raise HTTPException(status_code=400, detail="LaTeX source exceeds maximum length.")
    if "\\documentclass" not in tex_source:
        raise HTTPException(
            status_code=400,
            detail="Missing or invalid LaTeX document (\\documentclass required).",
        )

    return tex_source


def _read_tail_text(path: str, max_bytes: int) -> str:
    if not os.path.exists(path):
        return ""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            data = fh.read(max_bytes)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _build_sanitized_env(job_dir: str) -> dict[str, str]:
    texmf_var = os.path.join(job_dir, ".texmf-var")
    texmf_config = os.path.join(job_dir, ".texmf-config")
    os.makedirs(texmf_var, exist_ok=True)
    os.makedirs(texmf_config, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": job_dir,
        "TEXMFVAR": texmf_var,
        "TEXMFCONFIG": texmf_config,
        # Prevent reading/writing files outside the isolated job directory
        "openin_any": "p",
        "openout_any": "p",
    }


def _make_preexec_fn(cpu_limit_s: int, fsize_limit_bytes: int, nofile_limit: int):
    def _apply_limits() -> None:
        if resource is None:
            return
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_limit_bytes, fsize_limit_bytes))
        except (OSError, ValueError):
            pass
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit_s, cpu_limit_s))
        except (OSError, ValueError):
            pass
        try:
            _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            target_nofile = (
                min(nofile_limit, hard) if hard != resource.RLIM_INFINITY else nofile_limit
            )
            resource.setrlimit(resource.RLIMIT_NOFILE, (target_nofile, hard))
        except (OSError, ValueError):
            pass

    return _apply_limits


async def _run_single_pdflatex_pass(
    job_dir: str, env: dict[str, str], timeout_s: float
) -> tuple[int, bytes, bytes]:
    cpu_limit = max(2, int(math.ceil(timeout_s)) + 2)
    preexec = (
        _make_preexec_fn(cpu_limit, MAX_SUBPROCESS_FSIZE_BYTES, SUBPROCESS_NOFILE_LIMIT)
        if resource is not None
        else None
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            "pdflatex",
            "-no-shell-escape",
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-output-directory",
            ".",
            "main.tex",
            cwd=job_dir,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            preexec_fn=preexec,
        )
    except FileNotFoundError:
        raise CompilerUnavailableError("pdflatex binary is not installed on this host.")

    active_procs.add(proc)
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        return proc.returncode or 0, stdout_b or b"", stderr_b or b""
    except asyncio.TimeoutError:
        await _kill_process_group(proc)
        raise CompileTimeoutError("pdflatex timed out")
    except BaseException:
        await _kill_process_group(proc)
        raise
    finally:
        active_procs.discard(proc)


async def _run_pdflatex(latex_source: str) -> bytes:
    os.makedirs(TEMP_ROOT, exist_ok=True)
    job_dir = tempfile.mkdtemp(prefix="job_", dir=TEMP_ROOT)
    tex_path = os.path.join(job_dir, "main.tex")
    pdf_path = os.path.join(job_dir, "main.pdf")
    log_path = os.path.join(job_dir, "main.log")

    try:
        with open(tex_path, "w", encoding="utf-8") as f:
            f.write(latex_source)

        env = _build_sanitized_env(job_dir)
        deadline = time.monotonic() + COMPILE_TIMEOUT_S

        for pass_num in range(1, MAX_COMPILE_PASSES + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                raise CompileTimeoutError("pdflatex timed out")

            returncode, stdout_b, stderr_b = await _run_single_pdflatex_pass(
                job_dir, env, remaining
            )

            if returncode != 0 or not os.path.exists(pdf_path):
                log_text = _read_tail_text(log_path, MAX_LOG_TAIL_BYTES)
                if not log_text:
                    raw_out = stderr_b or stdout_b
                    log_text = raw_out[-MAX_LOG_TAIL_BYTES:].decode("utf-8", errors="replace")
                raise CompileSyntaxError(log_text)

            if pass_num < MAX_COMPILE_PASSES:
                log_scan = _read_tail_text(log_path, MAX_RERUN_SCAN_BYTES)
                if not any(marker in log_scan for marker in RERUN_MARKERS):
                    break
                if (deadline - time.monotonic()) <= 0.5:
                    break

        pdf_size = os.path.getsize(pdf_path)
        if pdf_size > MAX_PDF_BYTES:
            raise CompileSyntaxError("Compiled PDF exceeds maximum allowed size.")

        with open(pdf_path, "rb") as pf:
            pdf_bytes = pf.read()

        if not pdf_bytes.startswith(b"%PDF-"):
            raise CompileSyntaxError("Compiler produced an invalid PDF file.")

        return pdf_bytes
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


async def _acquire_semaphore_with_timeout(sem: asyncio.Semaphore, timeout: float) -> None:
    acquire_task = asyncio.create_task(sem.acquire())
    try:
        await asyncio.wait_for(asyncio.shield(acquire_task), timeout=timeout)
    except BaseException:
        if acquire_task.done():
            if not acquire_task.cancelled() and acquire_task.exception() is None:
                sem.release()
        else:
            acquire_task.cancel()
            try:
                await acquire_task
            except asyncio.CancelledError:
                pass
            else:
                sem.release()
        raise


def _consume_task_exception(task: asyncio.Task[tuple[bytes, int]]) -> None:
    if not task.cancelled():
        task.exception()


async def _execute_compile_job(latex_hash: str, latex_source: str) -> tuple[bytes, int]:
    global active_compiles, waiting_requests

    acquired = False
    try:
        try:
            await _acquire_semaphore_with_timeout(compile_semaphore, QUEUE_WAIT_TIMEOUT_S)
            acquired = True
        except asyncio.TimeoutError:
            _log_event("warn", "queue_timeout", waiting=waiting_requests, active=active_compiles)
            raise HTTPException(
                status_code=503,
                detail="Compiler queue wait timeout exceeded.",
                headers={"Retry-After": "2"},
            )
        finally:
            waiting_requests = max(0, waiting_requests - 1)

        active_compiles += 1
        start = time.monotonic()
        pdf_bytes = await _run_pdflatex(latex_source)
        duration_ms = int((time.monotonic() - start) * 1000)

        _set_cached_pdf(latex_hash, pdf_bytes)
        _log_event("info", "compile_ok", hash=latex_hash[:12], durationMs=duration_ms)
        return pdf_bytes, duration_ms
    finally:
        if acquired:
            active_compiles -= 1
            compile_semaphore.release()
        in_flight.pop(latex_hash, None)


async def _compile_with_queue(latex_source: str) -> tuple[bytes, int, str]:
    global waiting_requests

    latex_hash = hashlib.sha256(latex_source.strip().encode("utf-8")).hexdigest()

    cached = _get_cached_pdf(latex_hash)
    if cached is not None:
        return cached, 0, "HIT"

    existing = in_flight.get(latex_hash)
    if existing is not None:
        existing.waiters += 1
        start = time.monotonic()
        try:
            pdf_bytes, _ = await asyncio.shield(existing.task)
            return pdf_bytes, int((time.monotonic() - start) * 1000), "HIT-INFLIGHT"
        finally:
            existing.waiters -= 1
            if existing.waiters <= 0 and not existing.task.done():
                existing.task.cancel()

    if (active_compiles + waiting_requests) >= (MAX_CONCURRENT_COMPILES + MAX_WAITING_REQUESTS):
        _log_event("warn", "queue_full", waiting=waiting_requests, active=active_compiles)
        raise HTTPException(
            status_code=503,
            detail="Compiler queue is full. Please retry or use fallback.",
            headers={"Retry-After": "2"},
        )

    waiting_requests += 1
    task = asyncio.create_task(_execute_compile_job(latex_hash, latex_source))
    task.add_done_callback(_consume_task_exception)
    job = _InFlightJob(task=task, waiters=1)
    in_flight[latex_hash] = job

    try:
        pdf_bytes, duration_ms = await asyncio.shield(job.task)
        return pdf_bytes, duration_ms, "MISS"
    finally:
        job.waiters -= 1
        if job.waiters <= 0 and not job.task.done():
            job.task.cancel()


def _pdf_response(pdf_bytes: bytes, duration_ms: int, cache_status: str) -> Response:
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'inline; filename="resume.pdf"',
            "X-Content-Type-Options": "nosniff",
            "X-Compile-Duration-Ms": str(duration_ms),
            "X-Compile-Cache": cache_status,
        },
    )


@app.get("/health")
async def health() -> JSONResponse:
    pdflatex_ok = shutil.which("pdflatex") is not None
    temp_ok = os.path.isdir(TEMP_ROOT) and os.access(TEMP_ROOT, os.W_OK)
    healthy = pdflatex_ok and temp_ok
    payload = {
        "status": "ok" if healthy else "degraded",
        "service": "vitae-latex-compiler",
        "engine": "pdflatex",
        "pdflatexAvailable": pdflatex_ok,
        "tempRootWritable": temp_ok,
        "activeCompiles": active_compiles,
        "waitingRequests": waiting_requests,
        "maxConcurrent": MAX_CONCURRENT_COMPILES,
        "maxWaiting": MAX_WAITING_REQUESTS,
        "cachedPdfs": len(pdf_cache),
    }
    return JSONResponse(
        content=payload,
        status_code=200 if healthy else 503,
        headers={"Cache-Control": "no-store"},
    )


async def _handle_compile(latex_source: str) -> Response:
    try:
        pdf_bytes, duration_ms, cache_status = await _compile_with_queue(latex_source)
        return _pdf_response(pdf_bytes, duration_ms, cache_status)
    except CompileSyntaxError as exc:
        return Response(
            content=exc.log or "LaTeX compilation failed.",
            status_code=422,
            media_type="text/plain",
            headers={"Cache-Control": "no-store"},
        )
    except CompileTimeoutError as exc:
        return Response(
            content=str(exc),
            status_code=504,
            media_type="text/plain",
            headers={"Cache-Control": "no-store"},
        )
    except CompilerUnavailableError as exc:
        return Response(
            content=str(exc),
            status_code=503,
            media_type="text/plain",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )


@app.post("/data")
async def compile_data(request: Request, target: str = "main.tex") -> Response:
    _verify_secret(request)
    latex_source = await _extract_latex_source(
        request, target=os.path.basename(target) or "main.tex"
    )
    return await _handle_compile(latex_source)


@app.post("/compile")
async def compile_raw(request: Request) -> Response:
    _verify_secret(request)
    latex_source = await _extract_latex_source(request)
    return await _handle_compile(latex_source)
