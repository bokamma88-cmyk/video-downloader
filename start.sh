#!/usr/bin/env bash
# Start the API. Also starts the bgutil PO-token provider when it was built,
# so yt-dlp can fetch YouTube without account cookies.
set -uo pipefail

export PATH="$PWD/node/bin:$PATH"

if [ -f "$PWD/bgutil/server/build/main.js" ]; then
  node bgutil/server/build/main.js --port 4416 > /tmp/pot.log 2>&1 &
  echo "PO token provider started"
  sleep 2
else
  echo "PO token provider not available - YouTube may stay blocked"
fi


# ---- Cloudflare WARP (warp-plus, userspace SOCKS5, no root/TUN needed).
# Gives yt-dlp a Cloudflare egress IP, which sometimes gets past YouTube's
# "confirm you're not a bot" wall on datacenter IPs. Free, no account.
if [ "${WARP_ENABLE:-1}" != "0" ]; then
  if [ ! -x "$PWD/warp/warp-plus" ]; then
    echo "downloading warp-plus"
    if curl -fsSL "https://github.com/bepass-org/warp-plus/releases/download/v1.2.6/warp-plus_linux-amd64.zip" -o /tmp/wp.zip; then
      python -c "import zipfile;zipfile.ZipFile('/tmp/wp.zip').extractall('$PWD/warp')" && chmod +x "$PWD/warp/warp-plus"
    fi
  fi
  if [ -x "$PWD/warp/warp-plus" ]; then
    "$PWD/warp/warp-plus" -4 --bind 127.0.0.1:8086 > /tmp/warp.log 2>&1 &
    echo "warp-plus started (socks5 127.0.0.1:8086)"
    sleep 15
    tail -3 /tmp/warp.log
    export WARP_PROXY="socks5://127.0.0.1:8086"
  else
    echo "warp-plus unavailable - downloads stay direct"
  fi
fi

exec uvicorn app:app --host 0.0.0.0 --port "${PORT:-8000}" --timeout-keep-alive 75
