#!/bin/zsh
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

PORT="${PORT:-8787}"
if [ -f .env ]; then
  set -a
  source .env
  set +a
fi

cleanup() {
  echo "\n正在關閉字幕工作室..."
  [ -n "$CAFF_PID" ] && kill "$CAFF_PID" 2>/dev/null || true
  [ -n "$TUNNEL_PID" ] && kill "$TUNNEL_PID" 2>/dev/null || true
  [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

python3 server.py &
SERVER_PID=$!
sleep 1

# Prevent idle Mac sleep while the subtitle server is running
if command -v caffeinate >/dev/null 2>&1; then
  caffeinate -i -w "$SERVER_PID" &
  CAFF_PID=$!
fi

if [ "$1" = "--cloudflare" ]; then
  echo "🌐 正在開啟 Cloudflare 臨時外網通道..."
  /opt/homebrew/bin/cloudflared tunnel --protocol http2 --url "http://localhost:${PORT}" &
  TUNNEL_PID=$!
elif [ "$1" = "--public" ] || [ -n "$NGROK_DOMAIN" ]; then
  if [ -n "$NGROK_DOMAIN" ]; then
    echo "🌐 永久固定外網網址：https://${NGROK_DOMAIN}"
    /opt/homebrew/bin/ngrok http "--url=${NGROK_DOMAIN}" "${PORT}" --log stdout &
  else
    echo "🌐 正在開啟 ngrok 外網通道..."
    /opt/homebrew/bin/ngrok http "${PORT}" --log stdout &
  fi
  TUNNEL_PID=$!
fi

wait "$SERVER_PID"
