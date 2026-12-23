#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/qikink-ai-designer"
REPO_URL="https://github.com/soham7084/qikink-ai-designer-.git"

sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip git nginx

if [ ! -d "$APP_DIR" ]; then
  sudo git clone "$REPO_URL" "$APP_DIR"
  sudo chown -R "$USER:$USER" "$APP_DIR"
else
  cd "$APP_DIR" && git pull origin main
fi

cd "$APP_DIR"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r admin_server/requirements.txt

echo ""
echo "1. Copy your .env to $APP_DIR/.env"
echo "2. Install systemd service:"
echo "   sudo sed \"s/User=ubuntu/User=$USER/\" $APP_DIR/deploy/qikink-admin.service | sudo tee /etc/systemd/system/qikink-admin.service >/dev/null"
echo "   sudo systemctl daemon-reload && sudo systemctl enable --now qikink-admin"
echo "3. Configure Nginx reverse proxy on port 80 -> http://127.0.0.1:8765"
