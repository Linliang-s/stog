import argparse
import json
from pathlib import Path
import sys
from xml.etree import ElementTree

from . import auto
from .apply import execute, plan
from .bridge import Bridge, init, locate
from .common import Error, git, lock
from .source import DEFAULT, Rules


def parser():
    p = argparse.ArgumentParser(prog="stog", description="用原生 Git 工作树开发，本地回写 SVN，手动提交。")
    p.add_argument("--version", action="version", version="stog 0.2.0")
    p.add_argument("-C", type=Path, default=Path.cwd(), metavar="DIR", help="指定 Git 镜像、工作树或 SVN 根目录")
    subs = p.add_subparsers(dest="command", required=True)
    auto.configure(subs)
    start = subs.add_parser("init", help="从 SVN 工作副本创建本地 Git 镜像")
    start.add_argument("source", nargs="?", default=".", help="SVN 工作副本根目录")
    start.add_argument("dest", nargs="?", help="默认同级 <项目名>-git")
    start.add_argument("--config", type=Path, help="JSON 规则文件")
    start.add_argument("--dry-run", action="store_true", help="只读分析，不创建文件")
    start.add_argument("--list", action="store_true", help="列出选中的文件路径和保护状态")
    pull = subs.add_parser("pull", help="更新 SVN 后同步到 main")
    pull.add_argument("--local", action="store_true", help="只读本地 SVN，不执行 svn update")
    subs.add_parser("status", help="查看工作副本、基线和工作树")
    conf = subs.add_parser("config", help="显示配置或输出默认模板")
    conf.add_argument("--default", action="store_true", help="输出默认 JSON")
    conf.add_argument("--path", action="store_true", help="输出本地配置文件路径")
    copy = subs.add_parser("hydrate", help="向当前 Git 工作树补充忽略的本地配置，已有文件跳过")
    copy.add_argument("--dry-run", action="store_true")
    for cmd, help_text in (("diff", "预览回写差异"), ("apply", "预检或回写 SVN 工作副本")):
        sub = subs.add_parser(cmd, help=help_text)
        sub.add_argument("target", nargs="?", help="任务分支或提交，默认当前 Git 工作树 HEAD")
        if cmd == "apply":
            sub.add_argument("--yes", action="store_true", help="预检通过后实际写入，不提交")
        else:
            sub.add_argument("--stat", action="store_true", help="只列出文件")
    return p


def dispatch(args):
    cwd = args.C.resolve()
    cmd = args.command
    if cmd == "init":
        return init(cwd, args)
    if cmd == "config" and args.default:
        print(json.dumps(DEFAULT, indent=2, ensure_ascii=False))
        return
    b = Bridge(locate(cwd))
    if cmd == "auto":
        return auto.dispatch(b, args)
    if cmd == "config":
        print(b.config if args.path else json.dumps(Rules(b.config).data, indent=2, ensure_ascii=False))
    elif cmd == "status":
        b.status()
    elif cmd == "pull":
        with lock(b.meta):
            b.pull(args.local)
    elif cmd == "hydrate":
        with lock(b.meta):
            b.hydrate(cwd, args.dry_run)
    else:
        target = args.target
        if not target or target == "HEAD":
            if git(cwd, "status", "--porcelain", "-z"):
                print("注意  当前工作树有未提交内容，本次只读取 Git 提交。", file=sys.stderr)
            target = git(cwd, "rev-parse", "HEAD").decode().strip()
        if cmd == "apply" and args.yes:
            with lock(b.meta):
                changes = plan(b, target)
                if changes:
                    execute(b.root, changes)
        else:
            plan(b, target, patch=cmd == "diff" and not args.stat)
            print("仅预览，未回写。确认后使用 stog apply <分支或提交> --yes")


def main(argv=None):
    try:
        dispatch(parser().parse_args(argv))
        return 0
    except (Error, OSError, ValueError, ElementTree.ParseError) as err:
        print(f"stog: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("stog: 已中断，请检查工作副本状态", file=sys.stderr)
        return 130
