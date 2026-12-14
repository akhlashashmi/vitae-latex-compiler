# Vitae Private LaTeX Compiler (`uv` + `pdflatex`)

High-speed, Docker-free LaTeX compilation microservice optimized for **512 MB RAM / 2 vCPU** VPS instances (such as Amazon Lightsail Ubuntu).

## Features
- **Pre-Compiled `.fmt` Preamble Caching**: Automatically pre-compiles safe template preambles (`\documentclass` + `\usepackage` / `\moderncv*`) into reusable `pdflatex` `.fmt` dumps in persistent SSD cache (4–6x faster compiles) with zero-risk automatic fallback to standard `pdflatex`.
- **Smart `-draftmode` Pass 1**: Uses `-draftmode` on Pass 1 when 2-pass compilation is required (`moderncv`, `lastpage`, `\ref`, `tabularx`), skipping Pass 1 PDF generation while keeping single-pass documents at 1 pass.
- **Persistent Warm `TEXMFVAR` + Startup Warmup**: Keeps TeX font/map caches warm across requests and pre-warms the OS page cache in the background on startup.
- **2-Tier PDF Cache (Hot RAM + Persistent SSD)**: Tiny 4 MB RAM LRU (`HIT`) backed by a 100 MB SSD disk LRU (`HIT-DISK`) that survives restarts and deploys.
- **2-vCPU Concurrency & Worker-Aligned Timeouts**: Bounded `asyncio.Semaphore(2)` + FIFO queue (`MAX_WAITING_REQUESTS=10`, `10s` queue wait, `15s` compile cap — always under Cloudflare Worker's 30s timeout) with `503` backpressure and SHA-256 in-flight request coalescing.
- **Fork-Safe Sandboxing**: Runs as unprivileged user `vitae-compiler` with `prlimit` kernel rlimits (`RLIMIT_CPU`, `RLIMIT_FSIZE`, `RLIMIT_NOFILE`), `-no-shell-escape`, `openin_any=p`, `openout_any=p`, constant-time `X-Compiler-Secret` auth, and `systemd` `MemoryHigh=380M` / `MemoryMax=480M`.

## 1. Local Development

```bash
cd vitae-latex-compiler
uv sync
ALLOW_INSECURE_LOCAL=1 uv run uvicorn main:app --host 127.0.0.1 --port 8080
```

Run tests:
```bash
uv run pytest -v
```

## 2. Production Deployment / Upgrade on Amazon Lightsail (Ubuntu)

1. Copy the repository to your Lightsail instance (`ubuntu@<YOUR_LIGHTSAIL_IP>`).
2. Run the idempotent setup/deploy script:
   ```bash
   cd vitae-latex-compiler
   sudo bash scripts/setup-lightsail.sh
   ```
   On upgrades, your existing `LATEX_COMPILER_SECRET` in `/etc/vitae-compiler.env` is preserved. If upgrading from v2, you may also update `MAX_CONCURRENT_COMPILES=2`, `QUEUE_WAIT_TIMEOUT_S=10.0`, and `COMPILE_TIMEOUT_S=15.0` in `/etc/vitae-compiler.env` and run `sudo systemctl restart vitae-compiler`.
