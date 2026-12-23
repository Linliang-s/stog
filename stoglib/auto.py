"""Per-mirror polling service. Only a named local task branch can write back."""
import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from xml.etree import ElementTree

from .apply import execute, plan
from .common import Error, git, lock, save


def configure(subs):
    auto = subs.add_parser("auto", help="定时同步，默认只从 SVN 更新 Git")
    commands = auto.add_subparsers(dest="action", required=True)
    for action, desc in (("start", "后台启动"), ("run", "前台运行，Ctrl+C 停止"),
                         ("once", "执行一轮同步")):
        p = commands.add_parser(action, help=desc)
        p.add_argument("--local", action="store_true", help="只用本地 SVN，跳过 svn update")
        p.add_argument("--branch", metavar="NAME", help="自动回写指定本地分支的提交到 SVN 工作副本，含首次已有提交")
        if action != "once":
            p.add_argument("--interval", type=int, default=60, metavar="SECONDS",
                           help="每轮结束后的间隔秒数，默认 60")
    commands.add_parser("status", help="查看运行状态和最近一轮结果")
    commands.add_parser("stop", help="当前轮次安全结束后停止")


def tip_of(b, branch):
    ref = "refs/heads/" + branch
    if not branch or branch == "main" or branch.startswith("-"):
        raise Error("请指定本地任务分支，不能监听 main")
    git(b.repo, "check-ref-format", ref)
    try:
        return git(b.repo, "show-ref", "--verify", "--hash", ref).decode().strip()
    except Error as err:
        raise Error(f"找不到本地任务分支 {branch}") from err


def cycle(b, args, cache):
    with lock(b.meta):
        branch = args.branch
        if branch is not None:
            tip = tip_of(b, branch)
        rev = b.pull(args.local, automatic=True, cache=cache)
        message = f"SVN r{rev} → main {b.base()[:10]}"
        if branch is None:
            return message
        path = b.meta / "auto-cursors.json"
        cursors = json.loads(path.read_text()) if path.exists() else {}
        previous = cursors.get(branch)
        if previous == tip:
            return f"{message}，{branch} 没有新提交"
        changes = plan(b, tip, previous=previous, automatic=True)
        if tip_of(b, branch) != tip:
            raise Error("同步期间分支已变化，下一轮将重新预检")
        if changes:
            execute(b.root, changes)
        cursors[branch] = tip
        save(path, cursors)
        result = f"已回写 {len(changes)} 个文件，等待 SVN 审核" if changes else "无需回写"
        return f"{message}，{branch} {tip[:10]} {result}"


@contextlib.contextmanager
def lease(b):
    # OS releases the service lock even after an unexpected process exit.
    # A separate short-lived stog lock protects individual write operations.
    try:
        import fcntl
    except ImportError:
        raise Error("自动同步当前支持 macOS 和 Linux")
    with (b.meta / "source.json").open("rb") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def running(b):
    with lease(b) as available:
        return not available


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def read_state(b):
    path = b.meta / "auto.json"
    return json.loads(path.read_text()) if path.exists() else {}


def status(b):
    active = running(b)
    state = read_state(b)
    print("自动同步运行中" if active else "自动同步已停止")
    if not state:
        return
    mode = "本地 SVN" if state["local"] else "svn update"
    branch = state["branch"] or "关闭"
    print(f"{mode} → main  间隔 {state['interval']} 秒  回写分支 {branch}")
    if active:
        print(f"PID {state['pid']}  {state['phase']}")
    if state.get("success"):
        print(f"最近成功  {state['success']}")
    print(f"{state['time']}  第 {state['round']} 轮  {state['result']}")
    if state.get("details"):
        print(state["details"])


def stop(b):
    if not running(b):
        print("自动同步已停止")
        return
    # Request shutdown by file rather than sending a signal to a stored PID.
    (b.meta / "auto.stop").touch()
    deadline = time.monotonic() + 5
    while running(b):
        if time.monotonic() > deadline:
            print("已请求停止，正在等待当前操作结束，请用 stog auto status 查看")
            return
        time.sleep(0.1)
    print("自动同步已停止")


def serve(b, args):
    marker = b.meta / "auto.stop"
    marker.unlink(missing_ok=True)
    stopping = False

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    state = dict(pid=os.getpid(), branch=args.branch, interval=args.interval, local=args.local,
                 time=now(), round=0, result="已启动")
    cache = {}
    path = b.meta / "auto.json"
    try:
        while not stopping and not marker.exists():
            state.update(phase="正在同步", time=now(), round=state["round"] + 1)
            save(path, state)
            report = io.StringIO()
            try:
                with contextlib.redirect_stdout(report):
                    result = cycle(b, args, cache)
                state["success"] = now() + "  " + result
                phase = "等待下一轮"
            except (Error, OSError, ValueError, ElementTree.ParseError) as err:
                phase, result = "等待重试", f"本轮暂停，{err}"
            details = report.getvalue().strip()[-3000:]
            state.update(time=now(), phase=phase, result=result[:1800], details=details)
            save(path, state)
            print(f"{state['time']}  {result}", flush=True)
            deadline = time.monotonic() + args.interval
            while not stopping and not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.2)
    finally:
        state.update(phase="已停止")
        save(path, state)
        marker.unlink(missing_ok=True)


def start(b, args):
    if running(b):
        raise Error("此镜像已有同步任务，请先执行 stog auto stop")
    command = [sys.executable, str(Path(sys.argv[0]).resolve()), "-C", str(b.repo),
               "auto", "run", "--interval", str(args.interval)]
    if args.local:
        command.append("--local")
    if args.branch:
        command.extend(["--branch", args.branch])
    proc = subprocess.Popen(command, cwd=b.repo, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    deadline = time.monotonic() + 10
    while proc.poll() is None:
        if read_state(b).get("pid") == proc.pid and running(b):
            print(f"自动同步已启动，PID {proc.pid}，间隔 {args.interval} 秒")
            print("回写到 SVN 工作副本的分支 " + args.branch if args.branch else "仅同步 SVN → Git main")
            return
        if time.monotonic() > deadline:
            raise Error("等待后台启动超时，请用 stog auto status 核对状态")
        time.sleep(0.05)
    raise Error("未能启动后台任务，请使用 stog auto run 查看错误")


def dispatch(b, args):
    if args.action == "status":
        return status(b)
    if args.action == "stop":
        return stop(b)
    if getattr(args, "interval", 60) < 1:
        raise Error("同步间隔至少为 1 秒")
    if args.branch is not None:
        tip_of(b, args.branch)
    if args.action == "start":
        return start(b, args)
    with lease(b) as available:
        if not available:
            raise Error("此镜像已有同步任务，请先执行 stog auto stop")
        if args.action == "once":
            print(cycle(b, args, {}))
        else:
            serve(b, args)
