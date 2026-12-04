# Vitae Private LaTeX Compiler (`uv` + `pdflatex`)

Lightweight, Docker-free LaTeX compilation microservice optimized for **512 MB RAM / 2 vCPU** VPS instances (such as Amazon Lightsail Ubuntu).

## Features
- **Native `pdflatex` (TeX Live)**: 100% compatible with `moderncv` and all Vitae templates with zero runtime package downloads.
- **Multi-User Queue & Backpressure**: Bounded `asyncio.Semaphore(2)` + FIFO wait queue (`MAX_WAITING_REQUESTS=8`, `10s` wait cap). Returns `503` on overload so the Cloudflare Worker can fail over to `latexonline.cc`.
- **SHA-256 In-Flight Coalescing**: Identical concurrent compile requests share one `pdflatex` execution.
- **Zero Public Ports + Shared Secret**: Binds strictly to `127.0.0.1:8080` behind Cloudflare Tunnel and validates `X-Compiler-Secret` using `hmac.compare_digest`.
- **Sandboxed**: Runs as unprivileged user `vitae-compiler` with `-no-shell-escape`, `openin_any=p`, `openout_any=p`, and `systemd` `MemoryMax=380M`.

## 1. Local Development

```bash
cd latex-compiler
uv sync
ALLOW_INSECURE_LOCAL=1 uv run uvicorn main:app --host 127.0.0.1 --port 8080
```

Test health:
```bash
curl http://127.0.0.1:8080/health
```

## 2. Production Deployment on Amazon Lightsail (Ubuntu)

1. Copy `latex-compiler/` to your Lightsail instance (`ubuntu@13.236.153.1`).
2. Run the idempotent setup script:
   ```bash
   cd latex-compiler
   sudo bash scripts/setup-lightsail.sh
   ```
   Copy the generated `LATEX_COMPILER_SECRET` printed at the end.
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
