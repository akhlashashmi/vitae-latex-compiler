import asyncio
import io
import os
import shutil
import tarfile
from unittest.mock import patch

import httpx
import pytest

os.environ["LATEX_COMPILER_SECRET"] = "test-secret-token"

import main as compiler_app  # noqa: E402


VALID_TEX = r"\documentclass{article}\begin{document}Hello Vitae\end{document}"
FAKE_PDF = b"%PDF-1.4\n%fake-pdf-body\n%%EOF"
HAS_PDFLATEX = shutil.which("pdflatex") is not None


def _make_tar_bytes(files: dict[str, bytes], symlinks: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        if symlinks:
            for name, target in symlinks.items():
                info = tarfile.TarInfo(name=name)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tf.addfile(info)
    return buf.getvalue()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def reset_state(monkeypatch, tmp_path):
    compiler_app.pdf_cache.clear()
    compiler_app.pdf_cache_bytes = 0
    compiler_app.in_flight.clear()
    compiler_app.active_procs.clear()
    compiler_app.fmt_building.clear()
    compiler_app.active_compiles = 0
    compiler_app.waiting_requests = 0
    disk_dir = tmp_path / "pdfs"
    fmt_dir = tmp_path / "fmt"
    disk_dir.mkdir()
    fmt_dir.mkdir()
    monkeypatch.setattr(compiler_app, "PDF_DISK_CACHE_DIR", str(disk_dir))
    monkeypatch.setattr(compiler_app, "FMT_CACHE_DIR", str(fmt_dir))
    monkeypatch.setattr(compiler_app, "COMPILER_SECRET", "test-secret-token")
    monkeypatch.setattr(compiler_app, "ALLOW_INSECURE_LOCAL", False)
    monkeypatch.setattr(compiler_app, "MAX_CONCURRENT_COMPILES", 2)
    monkeypatch.setattr(compiler_app, "MAX_WAITING_REQUESTS", 8)
    monkeypatch.setattr(compiler_app, "QUEUE_WAIT_TIMEOUT_S", 10.0)
    monkeypatch.setattr(compiler_app, "COMPILE_TIMEOUT_S", 15.0)
    monkeypatch.setattr(compiler_app, "compile_semaphore", asyncio.Semaphore(2))


@pytest.mark.anyio
async def test_health_endpoint():
    transport = httpx.ASGITransport(app=compiler_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/health")
    data = res.json()
    assert data["service"] == "vitae-latex-compiler"
    assert data["engine"] == "pdflatex"
    assert data["maxConcurrent"] == 2
    if HAS_PDFLATEX:
        assert res.status_code == 200
        assert data["status"] == "ok"
        assert data["pdflatexAvailable"] is True
        assert data["tempRootWritable"] is True
    else:
        assert res.status_code == 503
        assert data["status"] == "degraded"


@pytest.mark.anyio
async def test_health_degraded_when_pdflatex_missing():
    with patch.object(compiler_app.shutil, "which", return_value=None):
        transport = httpx.ASGITransport(app=compiler_app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.get("/health")
    assert res.status_code == 503
    data = res.json()
    assert data["status"] == "degraded"
    assert data["pdflatexAvailable"] is False


@pytest.mark.anyio
async def test_auth_rejects_missing_and_wrong_secret(monkeypatch):
    transport = httpx.ASGITransport(app=compiler_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res_missing = await client.post("/compile", content=VALID_TEX)
        assert res_missing.status_code == 401

        res_wrong = await client.post(
            "/compile",
            content=VALID_TEX,
            headers={"X-Compiler-Secret": "wrong-secret"},
        )
        assert res_wrong.status_code == 401

        monkeypatch.setattr(compiler_app, "COMPILER_SECRET", "")
        res_unconfigured = await client.post("/compile", content=VALID_TEX)
        assert res_unconfigured.status_code == 503


@pytest.mark.anyio
async def test_data_multipart_tar_compile_and_cache_hit():
    tar_bytes = _make_tar_bytes({"main.tex": VALID_TEX.encode("utf-8")})
    calls = 0

    async def fake_run_pdflatex(latex_source: str) -> bytes:
        nonlocal calls
        calls += 1
        assert "\\documentclass" in latex_source
        return FAKE_PDF

    with patch.object(compiler_app, "_run_pdflatex", side_effect=fake_run_pdflatex):
        transport = httpx.ASGITransport(app=compiler_app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            res1 = await client.post(
                "/data?target=main.tex&command=pdflatex",
                headers={"X-Compiler-Secret": "test-secret-token"},
                files={"file": ("resume.tar", tar_bytes, "application/x-tar")},
            )
            assert res1.status_code == 200
            assert res1.headers["content-type"] == "application/pdf"
            assert res1.headers["x-compile-cache"] == "MISS"
            assert res1.content == FAKE_PDF

            res2 = await client.post(
                "/data?target=main.tex&command=pdflatex",
                headers={"X-Compiler-Secret": "test-secret-token"},
                files={"file": ("resume.tar", tar_bytes, "application/x-tar")},
            )
            assert res2.status_code == 200
            assert res2.headers["x-compile-cache"] == "HIT"
            assert calls == 1


@pytest.mark.anyio
async def test_rejects_symlinks_in_tar_and_invalid_latex():
    tar_symlink_only = _make_tar_bytes({}, symlinks={"main.tex": "/etc/passwd"})

    transport = httpx.ASGITransport(app=compiler_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res_sym = await client.post(
            "/data",
            headers={"X-Compiler-Secret": "test-secret-token"},
            files={"file": ("resume.tar", tar_symlink_only, "application/x-tar")},
        )
        assert res_sym.status_code == 400

        res_bad = await client.post(
            "/compile",
            headers={"X-Compiler-Secret": "test-secret-token"},
            content="not valid latex",
        )
        assert res_bad.status_code == 400


@pytest.mark.anyio
async def test_rejects_oversized_chunked_and_multipart_uploads(monkeypatch):
    monkeypatch.setattr(compiler_app, "MAX_UPLOAD_BYTES", 1024)

    async def oversized_stream():
        for _ in range(10):
            yield b"a" * 256

    transport = httpx.ASGITransport(app=compiler_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res_chunked = await client.post(
            "/compile",
            headers={"X-Compiler-Secret": "test-secret-token"},
            content=oversized_stream(),
        )
        assert res_chunked.status_code == 413

        res_multi = await client.post(
            "/data",
            headers={"X-Compiler-Secret": "test-secret-token"},
            files={"file": ("big.tex", b"x" * 2048, "text/plain")},
        )
        assert res_multi.status_code == 413


@pytest.mark.anyio
async def test_syntax_error_timeout_and_missing_binary():
    transport = httpx.ASGITransport(app=compiler_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with patch.object(
            compiler_app,
            "_run_pdflatex",
            side_effect=compiler_app.CompileSyntaxError("! Undefined control sequence."),
        ):
            res_422 = await client.post(
                "/compile",
                headers={"X-Compiler-Secret": "test-secret-token"},
                content=VALID_TEX,
            )
            assert res_422.status_code == 422
            assert "Undefined control sequence" in res_422.text

        with patch.object(
            compiler_app,
            "_run_pdflatex",
            side_effect=compiler_app.CompileTimeoutError("pdflatex timed out"),
        ):
            res_504 = await client.post(
                "/compile",
                headers={"X-Compiler-Secret": "test-secret-token"},
                content=VALID_TEX + " % t2",
            )
            assert res_504.status_code == 504

        with patch.object(
            compiler_app,
            "_run_pdflatex",
            side_effect=compiler_app.CompilerUnavailableError("pdflatex missing"),
        ):
            res_503 = await client.post(
                "/compile",
                headers={"X-Compiler-Secret": "test-secret-token"},
                content=VALID_TEX + " % t3",
            )
            assert res_503.status_code == 503


@pytest.mark.anyio
async def test_inflight_deduplication_coalesces_identical_requests():
    calls = 0

    async def slow_pdflatex(_: str) -> bytes:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.08)
        return FAKE_PDF

    with patch.object(compiler_app, "_run_pdflatex", side_effect=slow_pdflatex):
        transport = httpx.ASGITransport(app=compiler_app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            responses = await asyncio.gather(
                *[
                    client.post(
                        "/compile",
                        headers={"X-Compiler-Secret": "test-secret-token"},
                        content=VALID_TEX,
                    )
                    for _ in range(4)
                ]
            )

    assert calls == 1
    assert all(r.status_code == 200 and r.content == FAKE_PDF for r in responses)
    cache_headers = sorted(r.headers["x-compile-cache"] for r in responses)
    assert cache_headers == ["HIT-INFLIGHT", "HIT-INFLIGHT", "HIT-INFLIGHT", "MISS"]


@pytest.mark.anyio
async def test_leader_disconnect_does_not_abort_follower():
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def controlled_pdflatex(_: str) -> bytes:
        started.set()
        await proceed.wait()
        return FAKE_PDF

    with patch.object(compiler_app, "_run_pdflatex", side_effect=controlled_pdflatex):
        leader = asyncio.create_task(compiler_app._compile_with_queue(VALID_TEX))
        await started.wait()

        follower = asyncio.create_task(compiler_app._compile_with_queue(VALID_TEX))
        await asyncio.sleep(0.02)

        # Leader disconnects; follower must still succeed
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader

        proceed.set()
        pdf_bytes, _, cache_status = await follower
        assert pdf_bytes == FAKE_PDF
        assert cache_status == "HIT-INFLIGHT"


@pytest.mark.anyio
async def test_abandoned_job_cancels_underlying_compile():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hanging_pdflatex(_: str) -> bytes:
        started.set()
        try:
            await asyncio.sleep(10)
            return FAKE_PDF
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with patch.object(compiler_app, "_run_pdflatex", side_effect=hanging_pdflatex):
        leader = asyncio.create_task(compiler_app._compile_with_queue(VALID_TEX + " % abandon"))
        await started.wait()
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
        await asyncio.wait_for(cancelled.wait(), timeout=1.0)
        assert compiler_app.active_compiles == 0
        assert compiler_app.in_flight == {}


@pytest.mark.anyio
async def test_bounded_queue_returns_503_backpressure_when_saturated(monkeypatch):
    monkeypatch.setattr(compiler_app, "MAX_CONCURRENT_COMPILES", 2)
    monkeypatch.setattr(compiler_app, "MAX_WAITING_REQUESTS", 2)
    monkeypatch.setattr(compiler_app, "compile_semaphore", asyncio.Semaphore(2))

    async def slow_pdflatex(_: str) -> bytes:
        await asyncio.sleep(0.15)
        return FAKE_PDF

    with patch.object(compiler_app, "_run_pdflatex", side_effect=slow_pdflatex):
        transport = httpx.ASGITransport(app=compiler_app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            responses = await asyncio.gather(
                *[
                    client.post(
                        "/compile",
                        headers={"X-Compiler-Secret": "test-secret-token"},
                        content=f"{VALID_TEX} % user {i}",
                    )
                    for i in range(6)
                ]
            )

    statuses = sorted(r.status_code for r in responses)
    # 2 active + 2 queued = 4 succeed (200); remaining 2 rejected with 503 backpressure
    assert statuses == [200, 200, 200, 200, 503, 503]
    for r in responses:
        if r.status_code == 503:
            assert r.headers.get("retry-after") == "2"


def test_sanitized_env_strips_secrets(tmp_path):
    env = compiler_app._build_sanitized_env(str(tmp_path))
    assert "LATEX_COMPILER_SECRET" not in env
    assert env["openin_any"] == "p"
    assert env["openout_any"] == "p"
    assert env["HOME"] == str(tmp_path)
    assert os.path.isdir(env["TEXMFVAR"])


def test_read_tail_text_handles_large_log(tmp_path):
    log_file = tmp_path / "main.log"
    log_file.write_bytes(b"x" * 200_000 + b"FINAL_ERROR_LINE")
    tail = compiler_app._read_tail_text(str(log_file), 3500)
    assert len(tail) == 3500
    assert tail.endswith("FINAL_ERROR_LINE")


def test_cleanup_stale_job_dirs(tmp_path):
    stale = tmp_path / "job_old123"
    stale.mkdir()
    (stale / "main.tex").write_text("stale")
    keep = tmp_path / "other_dir"
    keep.mkdir()

    removed = compiler_app._cleanup_stale_job_dirs(str(tmp_path))
    assert removed == 1
    assert not stale.exists()
    assert keep.exists()


@pytest.mark.skipif(not HAS_PDFLATEX, reason="pdflatex not installed")
@pytest.mark.anyio
async def test_real_pdflatex_compile_and_sandbox():
    # 1. Real compile with cross-reference triggering 2nd pass
    tex_with_ref = (
        r"\documentclass{article}"
        r"\begin{document}"
        r"See section~\ref{sec:intro}."
        r"\section{Intro}\label{sec:intro}"
        r"Hello Vitae."
        r"\end{document}"
    )
    transport = httpx.ASGITransport(app=compiler_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/compile",
            headers={"X-Compiler-Secret": "test-secret-token"},
            content=tex_with_ref,
        )
        assert res.status_code == 200
        assert res.content.startswith(b"%PDF-")

        # 2. Sandbox blocks reading /etc/passwd via openin_any=p
        malicious_tex = (
            r"\documentclass{article}"
            r"\begin{document}"
            r"\input{/etc/passwd}"
            r"\end{document}"
        )
        res_blocked = await client.post(
            "/compile",
            headers={"X-Compiler-Secret": "test-secret-token"},
            content=malicious_tex,
        )
        assert res_blocked.status_code == 422
        assert "root:" not in res_blocked.text


@pytest.mark.anyio
async def test_disk_cache_survives_ram_eviction_and_normalizes_crlf():
    calls = 0

    async def fake_run_pdflatex(_: str) -> bytes:
        nonlocal calls
        calls += 1
        return FAKE_PDF

    with patch.object(compiler_app, "_run_pdflatex", side_effect=fake_run_pdflatex):
        transport = httpx.ASGITransport(app=compiler_app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            res1 = await client.post(
                "/compile",
                headers={"X-Compiler-Secret": "test-secret-token"},
                content=VALID_TEX,
            )
            assert res1.status_code == 200
            assert res1.headers["x-compile-cache"] == "MISS"

            # Wait briefly for background disk cache write
            await asyncio.sleep(0.05)

            # Simulate service restart (empty RAM cache) + CRLF line endings
            compiler_app.pdf_cache.clear()
            compiler_app.pdf_cache_bytes = 0
            crlf_tex = VALID_TEX.replace("\n", "\r\n") + "\r\n"
            res2 = await client.post(
                "/compile",
                headers={"X-Compiler-Secret": "test-secret-token"},
                content=crlf_tex,
            )
            assert res2.status_code == 200
            assert res2.headers["x-compile-cache"] == "HIT-DISK"
            assert res2.content == FAKE_PDF
            assert calls == 1


@pytest.mark.anyio
async def test_raw_tex_skips_tar_extraction_thread():
    with patch.object(compiler_app, "_extract_tex_from_tar_bytes") as tar_spy:
        with patch.object(compiler_app, "_run_pdflatex", return_value=FAKE_PDF):
            transport = httpx.ASGITransport(app=compiler_app.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                res = await client.post(
                    "/compile",
                    headers={"X-Compiler-Secret": "test-secret-token", "Content-Type": "text/plain"},
                    content=VALID_TEX,
                )
    assert res.status_code == 200
    tar_spy.assert_not_called()


def test_preamble_splitter_and_two_pass_detection():
    safe_doc = (
        "% METADATA: Name='Alex'\n"
        "\\documentclass[11pt,a4paper,sans]{moderncv}\n"
        "\\moderncvstyle{banking}\n"
        "\\moderncvcolor{blue}\n"
        "\\usepackage[utf8]{inputenc}\n"
        "\\begin{document}\nHello\n\\end{document}\n"
    )
    split = compiler_app._split_cacheable_preamble(safe_doc)
    assert split is not None
    fmt_key, preamble, remainder = split
    assert len(fmt_key) == 16
    assert "\\moderncvstyle{banking}" in preamble
    assert "\\begin{document}" in remainder
    assert compiler_app._likely_needs_two_passes(safe_doc) is True

    # Single-pass article without cross-refs
    assert compiler_app._likely_needs_two_passes(VALID_TEX) is False

    # Rejects unsafe/custom macro lines before \begin{document} from entering .fmt
    unsafe_preamble = "\\documentclass{article}\n\\newcommand{\\foo}{bar}\n\\begin{document}\nHi\n\\end{document}"
    assert compiler_app._split_cacheable_preamble(unsafe_preamble) is None


@pytest.mark.skipif(not HAS_PDFLATEX, reason="pdflatex not installed")
@pytest.mark.anyio
async def test_real_fmt_precompile_and_fast_reuse():
    doc1 = (
        "\\documentclass[11pt,a4paper]{article}\n"
        "\\usepackage[utf8]{inputenc}\n"
        "\\usepackage[T1]{fontenc}\n"
        "\\begin{document}\nFirst Vitae Doc\n\\end{document}\n"
    )
    doc2 = (
        "\\documentclass[11pt,a4paper]{article}\n"
        "\\usepackage[utf8]{inputenc}\n"
        "\\usepackage[T1]{fontenc}\n"
        "\\begin{document}\nSecond Vitae Doc\n\\end{document}\n"
    )
    split = compiler_app._split_cacheable_preamble(doc1)
    assert split is not None
    fmt_key, preamble, _ = split

    # Build .fmt explicitly and verify subsequent compile uses it cleanly
    await compiler_app._build_fmt_dump(fmt_key, preamble)
    fmt_file = f"{compiler_app._fmt_base_path(fmt_key)}.fmt"
    assert os.path.isfile(fmt_file)

    pdf = await compiler_app._run_pdflatex(doc2)
    assert pdf.startswith(b"%PDF-")
