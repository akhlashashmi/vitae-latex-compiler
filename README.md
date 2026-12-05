# Vitae Private LaTeX Compiler (`uv` + `pdflatex`)

Lightweight, Docker-free LaTeX compilation microservice optimized for **512 MB RAM / 2 vCPU** VPS instances (such as Amazon Lightsail Ubuntu).

## Features
- **Native `pdflatex` (TeX Live)**: Compatible with `moderncv` and Vitae templates with zero runtime package downloads, plus automatic 2-pass compilation when cross-references or page counts require a rerun.
- **Multi-User Queue & Backpressure**: Bounded `asyncio.Semaphore(2)` + FIFO wait queue (`MAX_WAITING_REQUESTS=8`, `10s` wait cap) with leak-safe timeout handling. Returns `503` on overload so the Cloudflare Worker can fail over cleanly.
- **SHA-256 In-Flight Coalescing**: Identical concurrent compile requests share one `pdflatex` execution, decoupled from leader disconnects so remaining followers still receive their PDF while abandoned jobs are killed immediately.
- **Zero Public Ports + Shared Secret**: Binds strictly to `127.0.0.1:8080` behind Cloudflare Tunnel and validates `X-Compiler-Secret` using `hmac.compare_digest`.
- **Hardened Sandboxing**: Runs as unprivileged user `vitae-compiler` with `-no-shell-escape`, `openin_any=p`, `openout_any=p`, a sanitized subprocess environment (secrets stripped), POSIX `RLIMIT_FSIZE`/`RLIMIT_CPU`/`RLIMIT_NOFILE` caps, streaming upload bounds, startup `/dev/shm` cleanup, and `systemd` `MemoryMax=380M`.

## 1. Local Development

```bash
cd vitae-latex-compiler
uv sync
ALLOW_INSECURE_LOCAL=1 uv run uvicorn main:app --host 127.0.0.1 --port 8080
```

Test health:
```bash
curl http://127.0.0.1:8080/health
```

Run tests:
```bash
uv run pytest -v
```

## 2. Production Deployment on Amazon Lightsail (Ubuntu)

1. Copy the repository to your Lightsail instance (`ubuntu@<YOUR_LIGHTSAIL_IP>`).
2. Run the idempotent setup/deploy script:
   ```bash
   cd vitae-latex-compiler
   sudo bash scripts/setup-lightsail.sh
   ```
   Copy the generated `LATEX_COMPILER_SECRET` printed at the end (on subsequent deploys, the existing secret is preserved and the service is automatically restarted).
3. **Lock down Lightsail Networking Firewall**:
   - Remove HTTP (`80`), HTTPS (`443`), and custom (`8080`) rules.
   - Restrict SSH (`22`) to your own IP address.
4. **Expose privately via Cloudflare Tunnel (`cloudflared`)**:
   - Install `cloudflared` on the VPS and route your hostname (e.g., `https://tex.yourdomain.com`) to `http://127.0.0.1:8080`.
5. **Connect the Cloudflare Worker**:
   - In `wrangler.toml` under `[vars]`:
     ```toml
     PRIVATE_LATEX_BASE = "https://tex.yourdomain.com"
     ```
   - Set the shared secret in Cloudflare:
     ```bash
     npx wrangler secret put LATEX_COMPILER_SECRET
     ```
