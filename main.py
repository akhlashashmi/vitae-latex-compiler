"""
Lightweight, high-speed, sandboxed LaTeX Compilation Microservice for Vitae Studio.

Optimized for 512 MB RAM / 2 vCPU VPS instances (no Docker):
- Uses native TeX Live `pdflatex` (100% compatible with moderncv, Cover Letters, & Custom Docs)
- Automatic pre-compiled `.fmt` preamble format caching (~4-6x faster compiles) with zero-risk fallback
- Smart `-draftmode` on Pass 1 when 2-pass compilation is required (skips Pass 1 PDF generation)
- Persistent warm `TEXMFVAR` / `TEXMFCONFIG` + non-blocking startup warmup
- 2-tier PDF cache: tiny hot RAM LRU (4 MB) + persistent SSD disk LRU (100 MB across restarts)
- Bounded FIFO queue (MAX_CONCURRENT_COMPILES=2 + MAX_WAITING_REQUESTS=10) with 503 backpressure
- SHA-256 in-flight request coalescing decoupled from leader disconnects
- Constant-time shared secret authentication (X-Compiler-Secret)
- Fork-safe kernel rlimits via `prlimit` + `-no-shell-escape`, `openin_any=p`, `openout_any=p`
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
import re
import shutil
import signal
import subprocess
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

# Tuned for 2 vCPU / 512 MB RAM Lightsail + 30s Cloudflare Worker timeout
MAX_CONCURRENT_COMPILES = max(1, int(os.environ.get("MAX_CONCURRENT_COMPILES", "2")))
MAX_WAITING_REQUESTS = max(1, int(os.environ.get("MAX_WAITING_REQUESTS", "10")))
QUEUE_WAIT_TIMEOUT_S = float(os.environ.get("QUEUE_WAIT_TIMEOUT_S", "10.0"))
COMPILE_TIMEOUT_S = float(os.environ.get("COMPILE_TIMEOUT_S", "15.0"))
MAX_COMPILE_PASSES = max(1, min(3, int(os.environ.get("MAX_COMPILE_PASSES", "2"))))

# L1 (hot RAM) + L2 (persistent SSD) PDF caches
MAX_CACHE_ENTRIES = max(0, int(os.environ.get("MAX_CACHE_ENTRIES", "10")))
MAX_CACHE_PDF_BYTES = int(os.environ.get("MAX_CACHE_PDF_BYTES", str(2 * 1024 * 1024)))
MAX_CACHE_TOTAL_BYTES = int(os.environ.get("MAX_CACHE_TOTAL_BYTES", str(4 * 1024 * 1024)))
MAX_DISK_CACHE_ENTRIES = max(0, int(os.environ.get("MAX_DISK_CACHE_ENTRIES", "400")))
MAX_DISK_CACHE_BYTES = int(os.environ.get("MAX_DISK_CACHE_BYTES", str(100 * 1024 * 1024)))

# Pre-compiled .fmt preamble cache
ENABLE_FMT_CACHE = os.environ.get("ENABLE_FMT_CACHE", "1") == "1"
MAX_FMT_ENTRIES = max(0, int(os.environ.get("MAX_FMT_ENTRIES", "16")))
WARMUP_ON_START = os.environ.get("WARMUP_ON_START", "1") == "1"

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

TWO_PASS_HINTS = (
    "{moderncv}",
    "{lastpage}",
    "\\pageref",
    "\\ref{",
    "\\tableofcontents",
    "{tabularx}",
)

# Strictly safe preamble directives eligible for .fmt precompilation
_SAFE_DOC_CLASS_RE = re.compile(r"^\\documentclass(?:\[[^\]]*\])?\{[a-zA-Z0-9_-]+\}\s*(?:%.*)?$")
_SAFE_PREAMBLE_LINE_RE = re.compile(
    r"^\\(?:usepackage(?:\[[^\]]*\])?\{[a-zA-Z0-9_,\s-]+\}|moderncv(?:style|color)(?:\[[^\]]*\])?\{[a-zA-Z0-9_-]+\})\s*(?:%.*)?$"
)

# Disk-backed temp dir (isolated via systemd PrivateTmp) + persistent cache root
DEFAULT_TEMP_ROOT = os.path.join(tempfile.gettempdir(), "vitae-tex")
TEMP_ROOT = os.environ.get("TEMP_ROOT", DEFAULT_TEMP_ROOT)
DEFAULT_CACHE_ROOT = os.path.join(tempfile.gettempdir(), "vitae-compiler-cache")
CACHE_ROOT = os.environ.get("CACHE_ROOT", DEFAULT_CACHE_ROOT)
TEXMF_VAR_DIR = os.path.join(CACHE_ROOT, "texmf-var")
TEXMF_CONFIG_DIR = os.path.join(CACHE_ROOT, "texmf-config")
PDF_DISK_CACHE_DIR = os.path.join(CACHE_ROOT, "pdfs")
FMT_CACHE_DIR = os.path.join(CACHE_ROOT, "fmt")

for _d in (TEMP_ROOT, CACHE_ROOT, TEXMF_VAR_DIR, TEXMF_CONFIG_DIR, PDF_DISK_CACHE_DIR, FMT_CACHE_DIR):
    os.makedirs(_d, exist_ok=True)


def _detect_pdflatex_version_tag() -> str:
    if not shutil.which("pdflatex"):
        return "none"
    try:
        out = subprocess.check_output(
            ["pdflatex", "--version"], stderr=subprocess.STDOUT, timeout=3.0
        )
        first_line = out.decode("utf-8", errors="replace").splitlines()[0].strip()
        return hashlib.sha256(first_line.encode("utf-8")).hexdigest()[:8]
    except Exception:
        return "default"


PDFLATEX_VERSION_TAG = _detect_pdflatex_version_tag()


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
background_tasks: set[asyncio.Task[object]] = set()
fmt_building: set[str] = set()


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


def _track_background_task(coro) -> asyncio.Task[object]:
    task: asyncio.Task[object] = asyncio.create_task(coro)
    background_tasks.add(task)

    def _done(t: asyncio.Task[object]) -> None:
        background_tasks.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                _log_event("warn", "background_task_failed", error=str(exc))

    task.add_done_callback(_done)
    return task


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


async def _warmup_engine() -> None:
    """Warm Linux page cache and persistent TEXMFVAR without blocking /health."""
    if not shutil.which("pdflatex"):
        return
    sample = (
        "\\documentclass[11pt,a4paper]{article}\n"
        "\\usepackage[utf8]{inputenc}\n"
        "\\usepackage[T1]{fontenc}\n"
        "\\begin{document}\nWarmup\n\\end{document}\n"
    )
    try:
        start = time.monotonic()
        await _run_pdflatex(sample)
        _log_event("info", "engine_warmup_ok", durationMs=int((time.monotonic() - start) * 1000))
    except Exception as exc:
        _log_event("warn", "engine_warmup_skipped", error=str(exc))


@asynccontextmanager
async def lifespan(_: FastAPI):
    for d in (TEMP_ROOT, CACHE_ROOT, TEXMF_VAR_DIR, TEXMF_CONFIG_DIR, PDF_DISK_CACHE_DIR, FMT_CACHE_DIR):
        os.makedirs(d, exist_ok=True)
    cleaned = _cleanup_stale_job_dirs(TEMP_ROOT)
    _log_event(
        "info",
        "service_start",
        tempRoot=TEMP_ROOT,
        cacheRoot=CACHE_ROOT,
        staleJobsCleaned=cleaned,
        pdflatexAvailable=bool(shutil.which("pdflatex")),
        prlimitAvailable=bool(shutil.which("prlimit")),
        fmtCacheEnabled=ENABLE_FMT_CACHE,
        maxConcurrent=MAX_CONCURRENT_COMPILES,
        maxWaiting=MAX_WAITING_REQUESTS,
    )
    if WARMUP_ON_START and shutil.which("pdflatex"):
        _track_background_task(_warmup_engine())
    try:
        yield
    finally:
        for job in list(in_flight.values()):
            if not job.task.done():
                job.task.cancel()
        for task in list(background_tasks):
            if not task.done():
                task.cancel()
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


def _normalize_latex_for_hash(latex_source: str) -> str:
    return latex_source.replace("\r\n", "\n").replace("\r", "\n").strip()


def _get_cached_pdf_ram(latex_hash: str) -> Optional[bytes]:
    buf = pdf_cache.get(latex_hash)
    if buf is not None:
        pdf_cache.move_to_end(latex_hash)
    return buf


def _set_cached_pdf_ram(latex_hash: str, pdf_bytes: bytes) -> None:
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


def _disk_cache_path(latex_hash: str) -> str:
    return os.path.join(PDF_DISK_CACHE_DIR, f"{latex_hash}.pdf")


def _get_cached_pdf_disk(latex_hash: str) -> Optional[bytes]:
    if MAX_DISK_CACHE_ENTRIES <= 0 or MAX_DISK_CACHE_BYTES <= 0:
        return None
    path = _disk_cache_path(latex_hash)
    try:
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as fh:
            data = fh.read()
        if not data.startswith(b"%PDF-"):
            try:
                os.unlink(path)
            except OSError:
                pass
            return None
        try:
            os.utime(path, None)
        except OSError:
            pass
        return data
    except OSError:
        return None


def _prune_disk_cache() -> None:
    if not os.path.isdir(PDF_DISK_CACHE_DIR):
        return
    try:
        entries: list[tuple[float, int, str]] = []
        total_bytes = 0
        for entry in os.scandir(PDF_DISK_CACHE_DIR):
            if entry.is_file(follow_symlinks=False) and entry.name.endswith(".pdf"):
                st = entry.stat()
                entries.append((st.st_mtime, st.st_size, entry.path))
                total_bytes += st.st_size
        if len(entries) <= MAX_DISK_CACHE_ENTRIES and total_bytes <= MAX_DISK_CACHE_BYTES:
            return
        entries.sort(key=lambda item: item[0])  # Oldest first
        while entries and (len(entries) > MAX_DISK_CACHE_ENTRIES or total_bytes > MAX_DISK_CACHE_BYTES):
            _, size, path = entries.pop(0)
            try:
                os.unlink(path)
            except OSError:
                pass
            total_bytes -= size
    except OSError:
        pass


def _set_cached_pdf_disk(latex_hash: str, pdf_bytes: bytes) -> None:
    if MAX_DISK_CACHE_ENTRIES <= 0 or MAX_DISK_CACHE_BYTES <= 0:
        return
    if len(pdf_bytes) > MAX_CACHE_PDF_BYTES:
        return
    try:
        os.makedirs(PDF_DISK_CACHE_DIR, exist_ok=True)
        final_path = _disk_cache_path(latex_hash)
        tmp_path = f"{final_path}.{os.getpid()}.{time.monotonic_ns()}.tmp"
        with open(tmp_path, "wb") as fh:
            fh.write(pdf_bytes)
        os.replace(tmp_path, final_path)
        _prune_disk_cache()
    except OSError:
        pass


def _count_disk_cache_entries() -> int:
    if not os.path.isdir(PDF_DISK_CACHE_DIR):
        return 0
    try:
        return sum(
            1
            for e in os.scandir(PDF_DISK_CACHE_DIR)
            if e.is_file(follow_symlinks=False) and e.name.endswith(".pdf")
        )
    except OSError:
        return 0


def _looks_like_tar_or_compressed(raw: bytes, content_type: str) -> bool:
    if "tar" in content_type or "gzip" in content_type or "octet-stream" in content_type:
        return True
    if len(raw) >= 2 and raw[:2] == b"\x1f\x8b":  # gzip
        return True
    if len(raw) >= 3 and raw[:3] == b"BZh":  # bzip2
        return True
    if len(raw) >= 6 and raw[:6] == b"\xfd7zXZ\x00":  # xz
        return True
    if len(raw) > 262 and raw[257:262] == b"ustar":  # POSIX tar header
        return True
    return False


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
    upload_content_type = content_type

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
                upload_content_type = (getattr(upload, "content_type", "") or "").lower()
                raw_payload = await _read_upload_bounded(upload, MAX_UPLOAD_BYTES)
        finally:
            await form.close()
    else:
        raw_payload = await _read_request_body_bounded(request, MAX_UPLOAD_BYTES)

    if not raw_payload:
        raise HTTPException(status_code=400, detail="Empty request payload.")
    if len(raw_payload) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Payload exceeds maximum upload limit.")

    tex_source: Optional[str] = None
    if _looks_like_tar_or_compressed(raw_payload, upload_content_type):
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
    os.makedirs(TEXMF_VAR_DIR, exist_ok=True)
    os.makedirs(TEXMF_CONFIG_DIR, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": job_dir,
        "TEXMFVAR": TEXMF_VAR_DIR,
        "TEXMFCONFIG": TEXMF_CONFIG_DIR,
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


def _split_cacheable_preamble(latex_source: str) -> Optional[tuple[str, str, str]]:
    """
    Extract a strictly safe leading preamble block (\\documentclass + \\usepackage / \\moderncv*)
    that can be pre-compiled into a reusable pdflatex `.fmt` image.
    Returns (fmt_key, preamble_text, remainder_text) or None if not eligible.
    """
    if not ENABLE_FMT_CACHE or MAX_FMT_ENTRIES <= 0:
        return None
    normalized = latex_source.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    preamble_lines: list[str] = []
    directive_count = 0
    seen_docclass = False
    split_idx = 0

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("%"):
            if seen_docclass:
                preamble_lines.append(line)
                split_idx = idx + 1
            continue
        if not seen_docclass:
            if _SAFE_DOC_CLASS_RE.match(stripped):
                seen_docclass = True
                directive_count += 1
                preamble_lines.append(stripped)
                split_idx = idx + 1
                continue
            return None
        if _SAFE_PREAMBLE_LINE_RE.match(stripped):
            directive_count += 1
            preamble_lines.append(stripped)
            split_idx = idx + 1
            continue
        break

    if not seen_docclass or directive_count < 2:
        return None

    remainder = "\n".join(lines[split_idx:])
    if "\\begin{document}" not in remainder:
        return None

    preamble_text = "\n".join(l for l in preamble_lines if l.strip() and not l.strip().startswith("%"))
    fmt_key = hashlib.sha256(f"{PDFLATEX_VERSION_TAG}\n{preamble_text}".encode("utf-8")).hexdigest()[:16]
    return fmt_key, preamble_text, remainder


def _fmt_base_path(fmt_key: str) -> str:
    return os.path.join(FMT_CACHE_DIR, f"vitae_{fmt_key}")


def _prune_fmt_cache() -> None:
    if not os.path.isdir(FMT_CACHE_DIR):
        return
    try:
        entries: list[tuple[float, str]] = []
        for entry in os.scandir(FMT_CACHE_DIR):
            if entry.is_file(follow_symlinks=False) and entry.name.endswith(".fmt"):
                entries.append((entry.stat().st_mtime, entry.path))
        if len(entries) <= MAX_FMT_ENTRIES:
            return
        entries.sort(key=lambda item: item[0])
        while len(entries) > MAX_FMT_ENTRIES:
            _, path = entries.pop(0)
            try:
                os.unlink(path)
            except OSError:
                pass
    except OSError:
        pass


async def _build_fmt_dump(fmt_key: str, preamble_text: str) -> None:
    if fmt_key in fmt_building or not shutil.which("pdflatex"):
        return
    fmt_file = f"{_fmt_base_path(fmt_key)}.fmt"
    if os.path.isfile(fmt_file):
        return
    fmt_building.add(fmt_key)
    build_dir = tempfile.mkdtemp(prefix="job_fmt_", dir=TEMP_ROOT)
    try:
        src_path = os.path.join(build_dir, "fmt_build.tex")
        await asyncio.to_thread(
            lambda: open(src_path, "w", encoding="utf-8").write(f"{preamble_text}\n\\dump\n")
        )
        env = _build_sanitized_env(build_dir)
        jobname = f"vitae_{fmt_key}"
        proc = await asyncio.create_subprocess_exec(
            "pdflatex",
            "-ini",
            "-no-shell-escape",
            "-interaction=nonstopmode",
            "-halt-on-error",
            f"-jobname={jobname}",
            "&pdflatex",
            "fmt_build.tex",
            cwd=build_dir,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        active_procs.add(proc)
        try:
            await asyncio.wait_for(proc.communicate(), timeout=12.0)
        except asyncio.TimeoutError:
            await _kill_process_group(proc)
            return
        finally:
            active_procs.discard(proc)

        built_fmt = os.path.join(build_dir, f"{jobname}.fmt")
        if proc.returncode == 0 and os.path.isfile(built_fmt):
            os.makedirs(FMT_CACHE_DIR, exist_ok=True)
            tmp_dest = f"{fmt_file}.{os.getpid()}.tmp"
            await asyncio.to_thread(shutil.copyfile, built_fmt, tmp_dest)
            os.replace(tmp_dest, fmt_file)
            await asyncio.to_thread(_prune_fmt_cache)
            _log_event("info", "fmt_built", fmtKey=fmt_key)
    except Exception as exc:
        _log_event("warn", "fmt_build_failed", fmtKey=fmt_key, error=str(exc))
    finally:
        fmt_building.discard(fmt_key)
        await asyncio.to_thread(shutil.rmtree, build_dir, True)


def _likely_needs_two_passes(latex_source: str) -> bool:
    if MAX_COMPILE_PASSES < 2:
        return False
    return any(hint in latex_source for hint in TWO_PASS_HINTS)


async def _run_single_pdflatex_pass(
    job_dir: str,
    env: dict[str, str],
    timeout_s: float,
    *,
    draftmode: bool = False,
    fmt_base: Optional[str] = None,
) -> tuple[int, bytes, bytes]:
    cpu_limit = max(2, int(math.ceil(timeout_s)) + 2)
    pdflatex_cmd = [
        "pdflatex",
        "-no-shell-escape",
        "-interaction=nonstopmode",
        "-halt-on-error",
    ]
    if draftmode:
        pdflatex_cmd.append("-draftmode")
    if fmt_base:
        pdflatex_cmd.append(f"-fmt={fmt_base}")
    pdflatex_cmd.extend(["-output-directory", ".", "main.tex"])

    prlimit_bin = shutil.which("prlimit")
    if prlimit_bin:
        cmd = [
            prlimit_bin,
            f"--cpu={cpu_limit}",
            f"--fsize={MAX_SUBPROCESS_FSIZE_BYTES}",
            f"--nofile={SUBPROCESS_NOFILE_LIMIT}",
            "--",
            *pdflatex_cmd,
        ]
        preexec = None
    else:
        cmd = pdflatex_cmd
        preexec = (
            _make_preexec_fn(cpu_limit, MAX_SUBPROCESS_FSIZE_BYTES, SUBPROCESS_NOFILE_LIMIT)
            if resource is not None
            else None
        )

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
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


async def _run_pdflatex_core(
    latex_source: str,
    *,
    fmt_base: Optional[str] = None,
    use_draft_pass1: bool = False,
) -> bytes:
    os.makedirs(TEMP_ROOT, exist_ok=True)
    job_dir = await asyncio.to_thread(tempfile.mkdtemp, "job_", None, TEMP_ROOT)
    tex_path = os.path.join(job_dir, "main.tex")
    pdf_path = os.path.join(job_dir, "main.pdf")
    log_path = os.path.join(job_dir, "main.log")

    try:
        await asyncio.to_thread(
            lambda: open(tex_path, "w", encoding="utf-8").write(latex_source)
        )

        env = _build_sanitized_env(job_dir)
        deadline = time.monotonic() + COMPILE_TIMEOUT_S

        for pass_num in range(1, MAX_COMPILE_PASSES + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                raise CompileTimeoutError("pdflatex timed out")

            is_draft = use_draft_pass1 and pass_num == 1 and MAX_COMPILE_PASSES >= 2
            returncode, stdout_b, stderr_b = await _run_single_pdflatex_pass(
                job_dir, env, remaining, draftmode=is_draft, fmt_base=fmt_base
            )

            if returncode != 0 or (not is_draft and not os.path.exists(pdf_path)):
                log_text = await asyncio.to_thread(_read_tail_text, log_path, MAX_LOG_TAIL_BYTES)
                if not log_text:
                    raw_out = stderr_b or stdout_b
                    log_text = raw_out[-MAX_LOG_TAIL_BYTES:].decode("utf-8", errors="replace")
                raise CompileSyntaxError(log_text)

            if is_draft:
                # Pass 1 was draftmode; always run Pass 2 to produce final PDF
                continue

            if pass_num < MAX_COMPILE_PASSES:
                log_scan = await asyncio.to_thread(_read_tail_text, log_path, MAX_RERUN_SCAN_BYTES)
                if not any(marker in log_scan for marker in RERUN_MARKERS):
                    break
                if (deadline - time.monotonic()) <= 0.5:
                    break

        if not os.path.exists(pdf_path):
            raise CompileSyntaxError("Compiler did not produce a PDF file.")

        pdf_size = os.path.getsize(pdf_path)
        if pdf_size > MAX_PDF_BYTES:
            raise CompileSyntaxError("Compiled PDF exceeds maximum allowed size.")

        pdf_bytes = await asyncio.to_thread(lambda: open(pdf_path, "rb").read())

        if not pdf_bytes.startswith(b"%PDF-"):
            raise CompileSyntaxError("Compiler produced an invalid PDF file.")

        return pdf_bytes
    finally:
        # Offload job directory cleanup so rmtree never blocks the response or event loop
        _track_background_task(asyncio.to_thread(shutil.rmtree, job_dir, True))


async def _run_pdflatex(latex_source: str) -> bytes:
    use_draft_pass1 = _likely_needs_two_passes(latex_source)
    split = _split_cacheable_preamble(latex_source)

    if split is not None:
        fmt_key, preamble_text, remainder = split
        fmt_base = _fmt_base_path(fmt_key)
        fmt_file = f"{fmt_base}.fmt"

        if os.path.isfile(fmt_file):
            try:
                try:
                    os.utime(fmt_file, None)
                except OSError:
                    pass
                return await _run_pdflatex_core(
                    remainder, fmt_base=fmt_base, use_draft_pass1=use_draft_pass1
                )
            except CompileSyntaxError:
                # Zero-risk fallback: retry cleanly with full unmodified LaTeX
                _log_event("warn", "fmt_compile_fallback", fmtKey=fmt_key)
        else:
            # Compile normally now; build .fmt in background for all subsequent compiles
            pdf_bytes = await _run_pdflatex_core(latex_source, use_draft_pass1=use_draft_pass1)
            _track_background_task(_build_fmt_dump(fmt_key, preamble_text))
            return pdf_bytes

    return await _run_pdflatex_core(latex_source, use_draft_pass1=use_draft_pass1)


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

        _set_cached_pdf_ram(latex_hash, pdf_bytes)
        _track_background_task(asyncio.to_thread(_set_cached_pdf_disk, latex_hash, pdf_bytes))
        _log_event("info", "compile_ok", hash=latex_hash[:12], durationMs=duration_ms)
        return pdf_bytes, duration_ms
    finally:
        if acquired:
            active_compiles -= 1
            compile_semaphore.release()
        in_flight.pop(latex_hash, None)


async def _compile_with_queue(latex_source: str) -> tuple[bytes, int, str]:
    global waiting_requests

    latex_hash = hashlib.sha256(_normalize_latex_for_hash(latex_source).encode("utf-8")).hexdigest()

    cached_ram = _get_cached_pdf_ram(latex_hash)
    if cached_ram is not None:
        return cached_ram, 0, "HIT"

    cached_disk = await asyncio.to_thread(_get_cached_pdf_disk, latex_hash)
    if cached_disk is not None:
        _set_cached_pdf_ram(latex_hash, cached_disk)
        return cached_disk, 0, "HIT-DISK"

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
        "prlimitAvailable": shutil.which("prlimit") is not None,
        "tempRootWritable": temp_ok,
        "fmtCacheEnabled": ENABLE_FMT_CACHE,
        "activeCompiles": active_compiles,
        "waitingRequests": waiting_requests,
        "maxConcurrent": MAX_CONCURRENT_COMPILES,
        "maxWaiting": MAX_WAITING_REQUESTS,
        "cachedPdfs": len(pdf_cache),
        "diskCachedPdfs": _count_disk_cache_entries(),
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
