#!/usr/bin/env bash
# One-time setup of the Telegram gateway on a fresh Ubuntu 22.04/24.04 VM
# (Oracle Cloud Always Free, Ampere A1 or AMD micro). Run as the default user:
#
#     curl -fsSL https://raw.githubusercontent.com/ofriimor/kids-of-the-future/main/deploy/cloud-gateway/setup.sh -o setup.sh
#     less setup.sh          # read it first
#     bash setup.sh
#
# Then follow docs/CLOUD-GATEWAY.md (copy .env, Telegram login, Tailscale).
# Nothing here opens a port to the internet: the gateway listens on 127.0.0.1
# and Tailscale Funnel carries HTTPS to it.
set -euo pipefail
REPO=https://github.com/ofriimor/kids-of-the-future.git

sudo apt-get update -y
sudo apt-get install -y git python3 python3-venv python3-pip build-essential curl

sudo useradd --system --home /opt/rktv --shell /usr/sbin/nologin rktv 2>/dev/null || true
if [ ! -d /opt/rktv/.git ]; then
  sudo git clone --depth 1 "$REPO" /opt/rktv
fi
sudo mkdir -p /opt/rktv/.telegram /opt/rktv/data
sudo python3 -m venv /opt/rktv/.venv
sudo /opt/rktv/.venv/bin/pip install --upgrade pip
sudo /opt/rktv/.venv/bin/pip install -r /opt/rktv/requirements.txt
sudo /opt/rktv/.venv/bin/python -c "import cryptg" || { echo "cryptg did not install: video would be very slow"; exit 1; }
sudo chown -R rktv:rktv /opt/rktv
sudo chmod 700 /opt/rktv/.telegram

sudo cp /opt/rktv/deploy/cloud-gateway/rktv-gateway.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable rktv-gateway   # starts at boot; started for the first time after the login

if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
echo
echo "Done. Next (docs/CLOUD-GATEWAY.md step 4): copy .env, log in to Telegram, start Tailscale."
