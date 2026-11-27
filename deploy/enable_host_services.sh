#!/usr/bin/env bash
set -euo pipefail

# 1. Optional 2G Swap (safe guard for 3.8G VPS)
if ! swapon --show | grep -q '/swapfile'; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# 2. Restrict .env permissions
chmod 600 /opt/wechat-article-kb/.env

# 3. Install & start systemd service
cp /opt/wechat-article-kb/deploy/wechat-article-kb.service /etc/systemd/system/wechat-article-kb.service
systemctl daemon-reload
systemctl enable --now wechat-article-kb
systemctl status wechat-article-kb --no-pager

# 4. Append site block to Caddyfile (idempotent) and reload Caddy
PUBLIC_DOMAIN="${PUBLIC_DOMAIN:-kb.example.com}"
if ! grep -q "$PUBLIC_DOMAIN" /etc/caddy/Caddyfile; then
  printf '\n' >> /etc/caddy/Caddyfile
  sed "s/kb\.example\.com/${PUBLIC_DOMAIN}/g" /opt/wechat-article-kb/deploy/Caddyfile.snippet >> /etc/caddy/Caddyfile
fi
caddy validate --config /etc/caddy/Caddyfile
systemctl reload caddy
echo "Done! Service live at https://${PUBLIC_DOMAIN}"
