"""
Local run/stop for phone supervision (Flask / Vite / generic).
State: workspace/.cipher/server.json
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

STATE_NAME = "server.json"


def _state_path(workspace: Path) -> Path:
    d = workspace / ".cipher"
    d.mkdir(parents=True, exist_ok=True)
    return d / STATE_NAME


def _load(workspace: Path) -> dict:
    p = _state_path(workspace)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(workspace: Path, data: dict) -> None:
    _state_path(workspace).write_text(json.dumps(data, indent=2), encoding="utf-8")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            return str(pid) in (out.stdout or "")
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _node_path_dirs() -> list[Path]:
    """Places where node/npm often live on this machine (venv nodeenv + installs)."""
    dirs: list[Path] = []
    # Explicit Cipher / oh layout
    for d in (
        Path(r"C:\oh\.venv\Scripts"),
        Path(r"C:\oh\.venv\src\node-v26.9.0-win-x64"),
        Path(r"C:\oh\.venv\src"),
    ):
        if d.is_dir():
            dirs.append(d)
    # Any node-v* under venv src
    src = Path(r"C:\oh\.venv\src")
    if src.is_dir():
        try:
            for child in src.iterdir():
                if child.is_dir() and child.name.startswith("node-"):
                    dirs.append(child)
        except Exception:
            pass
    local = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("ProgramFiles", "")
    for d in (
        Path(local) / "Programs" / "nodejs",
        Path(pf) / "nodejs",
        Path.home() / "AppData" / "Roaming" / "npm",
    ):
        if d.is_dir():
            dirs.append(d)
    # Dedup preserve order
    seen = set()
    out: list[Path] = []
    for d in dirs:
        key = str(d).lower()
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _which_npm() -> str | None:
    """Windows must use npm.cmd / npm.exe — bare 'npm' is often a Unix shell script (WinError 193)."""
    import shutil

    def _ok(path: str | None) -> str | None:
        if not path:
            return None
        low = path.lower()
        if os.name == "nt":
            # Reject extensionless / .sh scripts
            if low.endswith(".cmd") or low.endswith(".exe") or low.endswith(".bat"):
                return path
            # shutil.which("npm") may return ...\Scripts\npm with no extension
            cmd = path + ".cmd" if not path.lower().endswith(".cmd") else path
            if Path(cmd).is_file():
                return cmd
            return None
        return path

    for name in ("npm.cmd", "npm"):
        hit = _ok(shutil.which(name))
        if hit:
            return hit
    for d in _node_path_dirs():
        for name in ("npm.cmd", "npm.exe", "npm.bat"):
            c = d / name
            if c.is_file():
                return str(c)
    return None


def _which_node() -> str | None:
    import shutil

    def _ok(path: str | None) -> str | None:
        if not path:
            return None
        if os.name == "nt":
            low = path.lower()
            if low.endswith(".exe"):
                return path
            exe = path if low.endswith(".exe") else path + ".exe"
            if Path(exe).is_file():
                return exe
            return None
        return path

    hit = _ok(shutil.which("node")) or _ok(shutil.which("node.exe"))
    if hit:
        return hit
    for d in _node_path_dirs():
        for name in ("node.exe", "node"):
            c = d / name
            if c.is_file() and (os.name != "nt" or c.suffix.lower() == ".exe" or name == "node.exe"):
                if os.name == "nt" and c.suffix.lower() != ".exe":
                    continue
                return str(c)
    return None


def _env_with_node() -> dict:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    extras = [str(d) for d in _node_path_dirs()]
    if extras:
        sep = ";" if os.name == "nt" else ":"
        env["Path"] = sep.join(extras) + sep + env.get("Path", env.get("PATH", ""))
        env["PATH"] = env["Path"]
    return env


def _resolve_cmd(cmd: list[str]) -> list[str]:
    """Turn bare 'npm' into full path so Windows CreateProcess succeeds."""
    if not cmd:
        return cmd
    head = cmd[0]
    if head in ("npm", "npm.cmd"):
        npm = _which_npm()
        if not npm:
            raise FileNotFoundError(
                "npm not found. Install Node (nodeenv or nodejs.org) and ensure "
                "C:\\oh\\.venv\\Scripts is on PATH for the Cipher process."
            )
        return [npm] + cmd[1:]
    if head in ("node", "node.exe"):
        node = _which_node()
        if not node:
            raise FileNotFoundError("node not found on PATH / venv")
        return [node] + cmd[1:]
    return cmd


def detect_cmd(workspace: Path) -> tuple[list[str], str, int]:
    """
    Returns (cmd, kind, default_port)
    """
    ws = workspace.resolve()
    if (ws / "package.json").is_file():
        try:
            pkg = json.loads((ws / "package.json").read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") or {}
            if "dev" in scripts:
                port = 5173
                try:
                    for cfg in ("vite.config.js", "vite.config.mjs", "vite.config.ts"):
                        cp = ws / cfg
                        if cp.is_file():
                            txt = cp.read_text(encoding="utf-8", errors="replace")
                            m = re.search(r"port\s*:\s*(\d+)", txt)
                            if m:
                                port = int(m.group(1))
                                break
                except Exception:
                    pass
                # GEV and some apps use 4173
                if port == 5173:
                    try:
                        readme = (ws / "README.md").read_text(encoding="utf-8", errors="replace")[:4000]
                        if "4173" in readme:
                            port = 4173
                    except Exception:
                        pass
                    # package scripts or name often pin 4173
                    try:
                        if "4173" in json.dumps(scripts):
                            port = 4173
                    except Exception:
                        pass
                    if "gods-eye" in str(ws).lower() or "godseye" in str(ws).lower():
                        port = 4173
                # Prefer explicit --host for phone/tunnel binding
                return (
                    ["npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", str(port)],
                    "vite",
                    port,
                )
            if "start" in scripts:
                return (["npm", "start"], "node", 3000)
        except Exception:
            pass
        return (["npm", "run", "dev"], "node", 5173)
    for name in ("app.py", "main.py", "wsgi.py"):
        p = ws / name
        if p.is_file():
            try:
                t = p.read_text(encoding="utf-8", errors="replace")[:8000]
            except Exception:
                t = ""
            port = 5000
            m = re.search(r"port\s*=\s*(\d{2,5})", t)
            if m:
                port = int(m.group(1))
            if "Flask" in t or "flask" in t.lower():
                # Prefer flask run for consistent host/port
                return (
                    [sys.executable, "-m", "flask", "--app", name, "run", "--host", "0.0.0.0", "--port", str(port)],
                    "flask",
                    port,
                )
            return ([sys.executable, name], "python", port)
    if (ws / "manage.py").is_file():
        return (
            [sys.executable, "manage.py", "runserver", "127.0.0.1:8000"],
            "django",
            8000,
        )
    return ([], "none", 0)


def status(workspace: Path) -> str:
    st = _load(workspace)
    pid = int(st.get("pid") or 0)
    url = st.get("url") or ""
    kind = st.get("kind") or ""
    if pid and _pid_alive(pid):
        return f"Server running ({kind}) pid={pid} {url}".strip()
    if pid:
        return f"Server recorded but not running (dead pid={pid}). Say run the server."
    return "No server running."


def start(workspace: Path) -> str:
    workspace = workspace.resolve()
    st = _load(workspace)
    pid = int(st.get("pid") or 0)
    if pid and _pid_alive(pid):
        return f"Already running pid={pid} {st.get('url', '')}".strip()

    cmd, kind, port = detect_cmd(workspace)
    if not cmd:
        return "No runnable app detected (need app.py / package.json / manage.py)."

    log_path = workspace / ".cipher" / "server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    url = f"http://127.0.0.1:{port}"

    env = _env_with_node()
    try:
        cmd = _resolve_cmd(cmd)
    except FileNotFoundError as e:
        return f"Cannot start: {e}"

    try:
        logf = open(log_path, "a", encoding="utf-8", errors="replace")
        if os.name == "nt":
            # npm.cmd must be invoked via cmd.exe or it can fail as "not a valid Win32 application"
            run_cmd = cmd
            if cmd and str(cmd[0]).lower().endswith((".cmd", ".bat")):
                run_cmd = ["cmd.exe", "/c"] + cmd
            proc = subprocess.Popen(
                run_cmd,
                cwd=str(workspace),
                env=env,
                stdout=logf,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,  # type: ignore[attr-defined]
            )
        else:
            proc = subprocess.Popen(
                cmd,
                cwd=str(workspace),
                env=env,
                stdout=logf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except FileNotFoundError as e:
        npm = _which_npm()
        node = _which_node()
        return (
            f"Cannot start: {e}. "
            f"npm={npm!r} node={node!r}. "
            f"Put Node on PATH or install into C:\\oh\\.venv (nodeenv)."
        )
    except Exception as e:
        return f"Start failed: {e}"

    time.sleep(1.2)
    alive = _pid_alive(proc.pid)
    _save(
        workspace,
        {
            "pid": proc.pid,
            "cmd": cmd,
            "kind": kind,
            "port": port,
            "url": url,
            "log": str(log_path),
            "started": time.time(),
        },
    )
    if not alive:
        return f"Start attempted ({kind}) but process exited — see .cipher/server.log"
    return f"Started {kind} · {url} · pid={proc.pid}"


def stop(workspace: Path) -> str:
    st = _load(workspace)
    msgs = []
    for key in ("pid",):
        pid = int(st.get(key) or 0)
        if not pid:
            continue
        if not _pid_alive(pid):
            msgs.append(f"{key}={pid} already dead")
            continue
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            else:
                os.kill(pid, signal.SIGTERM)
                time.sleep(0.5)
                if _pid_alive(pid):
                    os.kill(pid, signal.SIGKILL)
            msgs.append(f"stopped {key}={pid}")
        except Exception as e:
            msgs.append(f"stop {key} failed: {e}")
    _save(workspace, {})
    return "; ".join(msgs) if msgs else "No server pid recorded."


def url(workspace: Path) -> str:
    st = _load(workspace)
    pub = (st.get("public_url") or "").strip()
    if pub:
        return pub
    pid = int(st.get("pid") or 0)
    u = st.get("url") or ""
    if pid and _pid_alive(pid) and u:
        return u
    if u:
        return f"{u} (process not running)"
    _, _, port = detect_cmd(workspace)
    if port:
        return f"http://127.0.0.1:{port} (not started yet)"
    return "No URL known — run the server first."


def lan_url(workspace: Path) -> str:
    """Return local + best-effort LAN URL for the running (or startable) dev server. No public tunnel."""
    workspace = workspace.resolve()
    st = _load(workspace)
    port = int(st.get("port") or 0)
    if not port:
        _, _, port = detect_cmd(workspace)
        port = port or 5173
    pid = int(st.get("pid") or 0)
    if not (pid and _pid_alive(pid)):
        msg = start(workspace)
        st = _load(workspace)
        port = int(st.get("port") or port)
        if not (int(st.get("pid") or 0) and _pid_alive(int(st.get("pid") or 0))):
            return f"Server not running. {msg}"
    local = f"http://127.0.0.1:{port}"
    lan = None
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            lan = f"http://{ip}:{port}"
    except Exception:
        pass
    lines = [
        f"Local: {local}",
        (f"Same Wi-Fi: {lan} (phone must be on this network; server should use --host 0.0.0.0)" if lan else "Same Wi-Fi: unknown (check ipconfig)"),
    ]
    return "\n".join(lines)
