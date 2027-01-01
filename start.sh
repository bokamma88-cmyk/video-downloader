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

exec uvicorn app:app --host 0.0.0.0 --port "${PORT:-8000}" --timeout-keep-alive 75
