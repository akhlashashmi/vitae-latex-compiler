import asyncio
import io
import os
import tarfile
from unittest.mock import patch

import httpx
import pytest

os.environ["LATEX_COMPILER_SECRET"] = "test-secret-token"

import main as compiler_app  # noqa: E402


VALID_TEX = r"\documentclass{article}\begin{document}Hello Vitae\end{document}"
FAKE_PDF = b"%PDF-1.4\n%fake-pdf-body\n%%EOF"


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


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    compiler_app.pdf_cache.clear()
    compiler_app.in_flight.clear()
    compiler_app.active_compiles = 0
    compiler_app.waiting_requests = 0
    monkeypatch.setattr(compiler_app, "COMPILER_SECRET", "test-secret-token")
    monkeypatch.setattr(compiler_app, "ALLOW_INSECURE_LOCAL", False)
    monkeypatch.setattr(compiler_app, "MAX_CONCURRENT_COMPILES", 2)
    monkeypatch.setattr(compiler_app, "MAX_WAITING_REQUESTS", 8)
    monkeypatch.setattr(
        compiler_app, "compile_semaphore", asyncio.Semaphore(2)
    )


@pytest.mark.anyio
async def test_health_endpoint():
    transport = httpx.ASGITransport(app=compiler_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/health")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert data["engine"] == "pdflatex"
    assert data["maxConcurrent"] == 2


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
