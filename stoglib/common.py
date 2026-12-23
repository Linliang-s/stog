"""Local commands and filesystem safeguards shared by both directions."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from contextlib import contextmanager


class Error(Exception):
    pass


def run(cwd, *args, data=None, env=None, check=True):
    # Do not let a surrounding Git hook or worktree redirect our index.
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    clean.update(env or {})
    result = subprocess.run(args, cwd=cwd, input=data, env=clean,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode:
        msg = (result.stderr or result.stdout).decode(errors="replace").strip()
        raise Error(f"{' '.join(args[:2])} 失败 ({result.returncode})\n{msg}")
    return result


def git(root, *args, **kw):
    return run(root, "git", *args, **kw).stdout


def svn(root, *args):
    return run(root, "svn", *args).stdout


def peg(name):
    return "./" + name + ("@" if "@" in name else "")


def safe(root, name):
    parts = name.split("/")
    if (any(p in ("", ".", "..") or p.casefold().rstrip(" .") in (".git", ".svn")
            or p.lower().startswith(("git~", "svn~")) for p in parts)
            or "\\" in name or any(ord(c) < 32 for c in name)
            or Path(name).is_absolute() or Path(name).drive):
        raise Error(f"不支持的路径 {name!r}")
    path = root
    for i, part in enumerate(parts):
        path = path / part
        if path.is_symlink():
            raise Error(f"拒绝操作符号链接 {path}")
        if i + 1 < len(parts):
            if path.exists() and not path.is_dir():
                raise Error(f"父路径不是目录 {path}")
            if any(os.path.lexists(path / d) for d in (".svn", ".git")):
                raise Error(f"检测到嵌套仓库 {path}")
    return path


def atomic(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".stog-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def save(path, obj):
    atomic(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode())


def pid_alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def lock_holder(path):
    try:
        text = path.read_text(encoding="utf8").strip()
        return int(text)
    except (OSError, ValueError):
        return None


def stale_lock(path):
    pid = lock_holder(path)
    return pid is None or not pid_alive(pid)


@contextmanager
def lock(meta):
    path = meta / "lock"
    stream = None
    for attempt in range(2):
        try:
            stream = path.open("x")
            break
        except FileExistsError:
            pid = lock_holder(path)
            if attempt == 0 and stale_lock(path):
                path.unlink(missing_ok=True)
                continue
            holder = f"（PID {pid}）" if pid else ""
            raise Error(f"已有 stog 任务{holder}。确认进程结束后才能移除锁 {path}")
    if stream is None:
        raise Error(f"无法获取锁 {path}")
    try:
        with stream:
            stream.write(str(os.getpid()))
        yield
    finally:
        path.unlink(missing_ok=True)
