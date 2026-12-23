#!/usr/bin/env bash
# Update the cloud gateway to the latest code and catalog, then restart it.
set -euo pipefail
sudo -u rktv git -C /opt/rktv pull --ff-only
sudo /opt/rktv/.venv/bin/pip install -q -r /opt/rktv/requirements.txt
sudo systemctl restart rktv-gateway
sleep 5
curl -fsS http://127.0.0.1:8787/health && echo
