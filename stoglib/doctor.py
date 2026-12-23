"""Check local tools, mirror metadata, and working-copy health."""
import sys

from . import auto
from .bridge import Bridge, locate
from .common import Error, lock_holder, run, stale_lock
from .source import Rules, info


def tool_version(cwd, *args):
    result = run(cwd, *args, check=False)
    text = (result.stdout or result.stderr).decode(errors="replace").strip().splitlines()
    return result.returncode == 0, (text[0] if text else "不可用")


def report(ok, label, detail):
    print(("通过  " if ok else "失败  ") + label + "  " + detail)
    return ok


def doctor(cwd):
    healthy = True
    py_ok = sys.version_info >= (3, 9)
    healthy &= report(py_ok, "Python", sys.version.split()[0])
    git_ok, git_ver = tool_version(cwd, "git", "--version")
    healthy &= report(git_ok, "Git", git_ver)
    svn_ok, svn_ver = tool_version(cwd, "svn", "--version", "--quiet")
    healthy &= report(svn_ok, "SVN", svn_ver)
    try:
        repo = locate(cwd)
        bridge = Bridge(repo)
    except Error as err:
        report(False, "项目", str(err))
        raise Error("发现问题，请按上面的失败项处理")
    healthy &= report(True, "Git 镜像", str(bridge.repo))
    healthy &= report(bridge.root.is_dir(), "SVN 工作副本", str(bridge.root))
    try:
        current = info(bridge.root)
        healthy &= report(current == (bridge.root, bridge.identity),
                          "工作副本身份", "路径、仓库标识和分支一致"
                          if current == (bridge.root, bridge.identity)
                          else "路径、仓库标识或分支已改变")
    except Error as err:
        healthy &= report(False, "工作副本身份", str(err))
    lock = bridge.meta / "lock"
    if lock.exists():
        pid = lock_holder(lock)
        if stale_lock(lock):
            healthy &= report(False, "锁", f"残留锁 {lock}" + (f"  PID {pid}" if pid else ""))
        else:
            healthy &= report(False, "锁", f"任务进行中 {lock}  PID {pid}")
    else:
        healthy &= report(True, "锁", "空闲")
    try:
        Rules(bridge.config)
        healthy &= report(True, "配置", str(bridge.config))
    except Error as err:
        healthy &= report(False, "配置", str(err))
    try:
        bridge.check_main()
        healthy &= report(True, "main", "干净且指向 stog 基线")
    except Error as err:
        healthy &= report(False, "main", str(err))
    try:
        scan = bridge.scan()
        scan.check_sync()
        healthy &= report(True, "同步条件",
                          f"快照 {len(scan.files)} 文件  变更 {len(scan.dirty)}")
    except Error as err:
        healthy &= report(False, "同步条件", str(err).splitlines()[0])
    if auto.running(bridge):
        state = auto.read_state(bridge)
        healthy &= report(True, "自动同步",
                          f"运行中  PID {state.get('pid', '?')}  {state.get('phase', '')}")
    else:
        healthy &= report(True, "自动同步", "已停止")
    log = bridge.meta / "auto.log"
    if log.exists():
        report(True, "自动同步日志", str(log))
    if healthy:
        print("检查完成")
        return True
    raise Error("发现问题，请按上面的失败项处理")
