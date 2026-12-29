"""Local read-only protocol smoke test. Pass an absolute path to the trusted Codex binary."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

exe = Path(sys.argv[1])
if not exe.is_absolute() or not exe.is_file():
    raise ValueError("Provide the absolute path to the native Codex binary")
missing = "00000000-0000-4000-8000-000000000001"
calls = [
    ("initialize", {"clientInfo": {"name": "local_audit", "version": "0.1"}}),
    ("initialized", None),
    ("thread/list", {"limit": 1}),
    ("thread/read", {"threadId": missing}),
    ("thread/resume", {"threadId": missing}),
    ("account/rateLimits/read", {}),
]
with tempfile.TemporaryDirectory(dir=Path.cwd()) as home:
    env = {k: os.environ[k] for k in ("PATH","SYSTEMROOT","WINDIR","COMSPEC","PATHEXT","LANG") if k in os.environ}
    env.update(CODEX_HOME=home, HOME=home, USERPROFILE=home, TEMP=home, TMP=home, APPDATA=home, LOCALAPPDATA=home)
    (Path(home) / "config.toml").write_text('cli_auth_credentials_store = "file"\n[analytics]\nenabled = false\n')
    p = subprocess.Popen([str(exe), "app-server", "--stdio"], cwd=Path.cwd(), env=env,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         encoding="utf-8")
    import threading
    timeout = threading.Timer(45, p.kill)
    timeout.start()
    try:
        for i, (method, params) in enumerate(calls):
            msg = {"method": method}
            if params is not None:
                msg.update(id=i, params=params)
            p.stdin.write(json.dumps(msg)+"\n")
            p.stdin.flush()
            if params is None:
                continue
            for line in p.stdout:
                reply = json.loads(line)
                if reply.get("id") != i:
                    continue
                if "error" in reply:
                    error = reply["error"]
                    print(method, "error", error["code"], error["message"].replace(home,"<tmp>").replace(missing,"<id>")[:180])
                elif method == "thread/list":
                    print(method, "count", len(reply["result"]["data"]))
                else:
                    print(method, "ok", sorted(reply["result"]))
                break
            else:
                raise RuntimeError("EOF or timeout")
    finally:
        p.stdin.close()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        timeout.cancel()
