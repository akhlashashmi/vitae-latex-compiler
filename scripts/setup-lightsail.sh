#!/usr/bin/env bash
set -euo pipefail

# Idempotent setup script for Ubuntu 22.04/24.04 on Amazon Lightsail (512 MB RAM / 2 vCPUs / 20 GB SSD).
# Installs:
#   - 2 GB swapfile (OOM protection)
#   - Minimal TeX Live (pdflatex + moderncv + resume packages, no docs/src bloat)
#   - uv + Python FastAPI/Uvicorn service under dedicated non-root user `vitae-compiler`
#   - systemd service bound strictly to 127.0.0.1:8080
#   - ufw + fail2ban SSH hardening
#
# Run as root or with sudo:
#   sudo bash setup-lightsail.sh

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root: sudo bash $0"
  exit 1
fi

APP_DIR="/opt/vitae-latex-compiler"
ENV_FILE="/etc/vitae-compiler.env"
SERVICE_USER="vitae-compiler"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "[1/7] Configuring 2 GB swapfile for 512 MB RAM stability..."
if ! swapon --show | grep -q "/swapfile"; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  if ! grep -q "^/swapfile " /etc/fstab; then
    echo "/swapfile none swap sw 0 0" >> /etc/fstab
  fi
fi
sysctl -w vm.swappiness=10 >/dev/null
if ! grep -q "^vm.swappiness=" /etc/sysctl.conf; then
  echo "vm.swappiness=10" >> /etc/sysctl.conf
fi

echo "[2/7] Installing minimal TeX Live (pdflatex) + security tools..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
  texlive-latex-base \
  texlive-latex-recommended \
  texlive-fonts-recommended \
  texlive-fonts-extra \
  texlive-latex-extra \
  curl \
  ca-certificates \
  ufw \
  fail2ban

echo "[3/7] Installing uv..."
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="/usr/local/bin" sh
fi

echo "[4/7] Creating dedicated unprivileged user '${SERVICE_USER}'..."
if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

echo "[5/7] Deploying application to ${APP_DIR}..."
mkdir -p "${APP_DIR}"
cp "${SOURCE_DIR}/pyproject.toml" "${APP_DIR}/pyproject.toml"
cp "${SOURCE_DIR}/main.py" "${APP_DIR}/main.py"
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${APP_DIR}"

su -s /bin/bash "${SERVICE_USER}" -c "cd '${APP_DIR}' && uv sync --no-dev" || {
  # Fallback if HOME is not writable for uv cache
  UV_CACHE_DIR="/tmp/uv-cache-${SERVICE_USER}" uv sync --project "${APP_DIR}" --no-dev
  chown -R "${SERVICE_USER}:${SERVICE_USER}" "${APP_DIR}"
}

echo "[6/7] Generating shared secret & systemd unit..."
if [[ ! -f "${ENV_FILE}" ]]; then
  SECRET="$(openssl rand -hex 32)"
  cat > "${ENV_FILE}" <<EOF
LATEX_COMPILER_SECRET=${SECRET}
MAX_CONCURRENT_COMPILES=2
MAX_WAITING_REQUESTS=8
QUEUE_WAIT_TIMEOUT_S=10.0
COMPILE_TIMEOUT_S=15.0
MAX_CACHE_ENTRIES=20
EOF
  chmod 600 "${ENV_FILE}"
  chown "${SERVICE_USER}:${SERVICE_USER}" "${ENV_FILE}"
  echo "================================================================"
  echo "GENERATED LATEX_COMPILER_SECRET (save this for wrangler secret!):"
  echo "${SECRET}"
  echo "================================================================"
else
  echo "Existing ${ENV_FILE} preserved."
fi

cat > /etc/systemd/system/vitae-compiler.service <<EOF
[Unit]
Description=Vitae Private LaTeX Compiler (uv + pdflatex)
After=network.target

[Service]
Type=simple
User=${SERVICE_USER}
Group=${SERVICE_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${APP_DIR}/.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8080 --workers 1 --log-level warning
Restart=always
RestartSec=2

# Hardening & 512 MB RAM protection
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/dev/shm
MemoryMax=380M

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now vitae-compiler.service

echo "[7/7] Configuring UFW firewall (SSH only; HTTP stays bound to 127.0.0.1)..."
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw --force enable
systemctl enable --now fail2ban

echo "Setup complete! Local health check:"
curl -s http://127.0.0.1:8080/health || true
echo ""
echo "Next steps:"
echo "  1. Close ports 80, 443, and 8080 in the AWS Lightsail Networking Firewall."
echo "  2. Install cloudflared and point your tunnel (e.g. https://tex.yourdomain.com) to http://127.0.0.1:8080."
echo "  3. Set PRIVATE_LATEX_BASE in wrangler.toml and run: npx wrangler secret put LATEX_COMPILER_SECRET"
