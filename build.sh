#!/usr/bin/env bash
# Build step for the free Render instance.
# Installs Python deps, plus Node and the bgutil PO-token provider that lets
# yt-dlp get past YouTube's "Sign in to confirm you're not a bot" check
# without any account cookies.
set -uo pipefail

echo "== python deps"
pip install --upgrade pip >/dev/null 2>&1 || true
pip install -r requirements.txt || exit 1

echo "== node"
NODE_VER=${NODE_VER:-v22.14.0}
if [ ! -x "$PWD/node/bin/node" ]; then
  if curl -fsSL "https://nodejs.org/dist/${NODE_VER}/node-${NODE_VER}-linux-x64.tar.xz" -o /tmp/node.tar.xz; then
    mkdir -p "$PWD/node"
    tar -xJf /tmp/node.tar.xz -C "$PWD/node" --strip-components=1 && echo "node ok"
  else
    echo "node download failed - continuing without PO tokens"
  fi
fi
export PATH="$PWD/node/bin:$PATH"
node --version 2>/dev/null || echo "no node"

echo "== bgutil PO token provider"
if [ ! -f "$PWD/bgutil/server/build/main.js" ]; then
  if git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git bgutil; then
    (
      cd bgutil/server || exit 1
      npm install --no-audit --no-fund && npx tsc
    ) || echo "bgutil build failed - continuing without PO tokens"
  else
    echo "bgutil clone failed - continuing without PO tokens"
  fi
fi

echo "== build done"
