"""
Bootstraps the bgutil PO-token provider inside the running instance.

YouTube answers "Sign in to confirm you're not a bot" for datacenter IPs unless
yt-dlp can present a proof-of-origin token. The bgutil provider mints those
tokens without any account. It needs Node, which the Python runtime does not
ship, so we fetch a portable Node build and compile the provider once per
instance, in the background, while the API keeps serving requests.

Nothing here needs a paid service, a card, or an account.
"""

import os
import shutil
import subprocess
import tarfile
import threading
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("POT_ROOT", "/tmp/potboot"))
NODE_DIR = ROOT / "node"
BGUTIL = ROOT / "bgutil"
SERVER_JS = BGUTIL / "server" / "build" / "main.js"
MARKER = ROOT / "ready"
NODE_VER = os.environ.get("NODE_VER", "v22.14.0")
PORT = os.environ.get("POT_PORT", "4416")

_state = {"status": "idle", "log": []}
_lock = threading.Lock()


def status() -> dict:
    return dict(_state)


def _log(msg: str) -> None:
    _state["log"].append(str(msg)[-300:])
    _state["log"] = _state["log"][-40:]


def _download_node() -> bool:
    if (NODE_DIR / "bin" / "node").exists():
        return True
    ROOT.mkdir(parents=True, exist_ok=True)
    url = f"https://nodejs.org/dist/{NODE_VER}/node-{NODE_VER}-linux-x64.tar.xz"
    tar_path = ROOT / "node.tar.xz"
    _log(f"downloading {url}")
    urllib.request.urlretrieve(url, tar_path)
    with tarfile.open(tar_path, "r:xz") as tf:
        members = tf.getmembers()
        top = members[0].name.split("/")[0]
        tf.extractall(ROOT)
    extracted = ROOT / top
    if NODE_DIR.exists():
        shutil.rmtree(NODE_DIR, ignore_errors=True)
    extracted.rename(NODE_DIR)
    tar_path.unlink(missing_ok=True)
    return (NODE_DIR / "bin" / "node").exists()


def _build_provider() -> bool:
    if SERVER_JS.exists():
        return True
    env = dict(os.environ)
    env["PATH"] = f"{NODE_DIR / 'bin'}:{env.get('PATH', '')}"
    env["NODE_ENV"] = "development"          # devDependencies hold typescript
    env.pop("NPM_CONFIG_PRODUCTION", None)
    if not BGUTIL.exists():
        _log("cloning bgutil")
        subprocess.run(
            ["git", "clone", "--depth", "1",
             "https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git", str(BGUTIL)],
            check=True, capture_output=True, env=env,
        )
    _log("npm install")
    npm = subprocess.run(["npm", "install", "--include=dev", "--no-audit", "--no-fund"],
                         cwd=BGUTIL / "server", capture_output=True, text=True, env=env)
    if npm.returncode != 0:
        _log("npm failed: " + (npm.stderr or npm.stdout or "")[-400:])
        return False
    _log("tsc")
    tsc = subprocess.run([str(NODE_DIR / "bin" / "npx"), "tsc"], cwd=BGUTIL / "server",
                         capture_output=True, text=True, env=env)
    if tsc.returncode != 0:
        _log("tsc failed: " + (tsc.stderr or tsc.stdout or "")[-400:])
        return False
    return SERVER_JS.exists()


def _spawn_provider() -> None:
    env = dict(os.environ)
    env["PATH"] = f"{NODE_DIR / 'bin'}:{env.get('PATH', '')}"
    subprocess.Popen(
        [str(NODE_DIR / "bin" / "node"), str(SERVER_JS), "--port", PORT],
        cwd=str(BGUTIL / "server"), env=env,
        stdout=open("/tmp/pot.log", "ab"), stderr=subprocess.STDOUT,
    )
    _log(f"provider started on {PORT}")


def ensure_provider(blocking: bool = False) -> None:
    """Start the bootstrap in a background thread (or block, for a one-off check)."""

    def run():
        with _lock:
            if _state["status"] in ("ready", "working"):
                return
            _state["status"] = "working"
            try:
                if not _download_node():
                    _state["status"] = "no-node"
                    return
                if not _build_provider():
                    _state["status"] = "no-provider"
                    return
                _spawn_provider()
                MARKER.write_text("ok")
                _state["status"] = "ready"
            except Exception as exc:  # noqa: BLE001
                _log(f"error: {exc}")
                _state["status"] = "error"

    if blocking:
        run()
    else:
        threading.Thread(target=run, daemon=True).start()
