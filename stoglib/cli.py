import argparse
import json
from pathlib import Path
import sys
from xml.etree import ElementTree

from . import auto
from . import __version__
from .apply import execute, plan
from .bridge import Bridge, init, locate
from .common import Error, git, lock
from .doctor import doctor
from .source import DEFAULT, Rules, load_template


def parser():
    p = argparse.ArgumentParser(prog="stog", description="用原生 Git 工作树开发，本地回写 SVN，手动提交。")
    p.add_argument("--version", action="version", version=f"stog {__version__}")
    p.add_argument("-C", type=Path, default=Path.cwd(), metavar="DIR", help="指定 Git 镜像、工作树或 SVN 根目录")
    subs = p.add_subparsers(dest="command", required=True)
    auto.configure(subs)
    start = subs.add_parser("init", help="从 SVN 工作副本创建本地 Git 镜像")
    start.add_argument("source", nargs="?", default=".", help="SVN 工作副本根目录")
    start.add_argument("dest", nargs="?", help="默认同级 <项目名>-git")
    start.add_argument("--config", type=Path, help="JSON 规则文件")
    start.add_argument("--template", help="内置规则模板，如 spring-boot、maven、node")
    start.add_argument("--dry-run", action="store_true", help="只读分析，不创建文件")
    start.add_argument("--list", action="store_true", help="列出选中的文件路径和保护状态")
    pull = subs.add_parser("pull", help="更新 SVN 后同步到 main")
    pull.add_argument("--local", action="store_true", help="只读本地 SVN，不执行 svn update")
    subs.add_parser("status", help="查看工作副本、基线和工作树")
    subs.add_parser("doctor", help="检查工具、镜像、工作副本和锁状态")
    conf = subs.add_parser("config", help="显示配置或输出默认模板")
    conf.add_argument("--default", action="store_true", help="输出默认 JSON")
    conf.add_argument("--template", help="输出内置规则模板")
    conf.add_argument("--path", action="store_true", help="输出本地配置文件路径")
    copy = subs.add_parser("hydrate", help="向当前 Git 工作树补充忽略的本地配置，已有文件跳过")
    copy.add_argument("--dry-run", action="store_true")
    tree = subs.add_parser("worktree", help="创建任务工作树，默认复制本地配置")
    tree_subs = tree.add_subparsers(dest="action", required=True)
    add = tree_subs.add_parser("add", help="从 main 创建工作树")
    add.add_argument("path", help="新工作树目录")
    add.add_argument("-b", "--branch", help="分支名，默认使用目录名")
    add.add_argument("--no-hydrate", action="store_true", help="不复制 local 配置")
    for cmd, help_text in (("diff", "预览回写差异"), ("apply", "预检或回写 SVN 工作副本")):
        sub = subs.add_parser(cmd, help=help_text)
        sub.add_argument("target", nargs="?", help="任务分支或提交，默认当前 Git 工作树 HEAD")
        if cmd == "apply":
            sub.add_argument("--yes", action="store_true", help="预检通过后实际写入，不提交")
        else:
            sub.add_argument("--stat", action="store_true", help="只列出文件")
    return p


def resolve_rules(args):
    if getattr(args, "template", None) and getattr(args, "config", None):
        raise Error("请只指定 --config 或 --template")
    if getattr(args, "template", None):
        args.rules = load_template(args.template)
        args.config = None
    else:
        args.rules = None


def dispatch(args):
    cwd = args.C.resolve()
    cmd = args.command
    if cmd == "init":
        resolve_rules(args)
        return init(cwd, args)
    if cmd == "config" and (args.default or args.template):
        data = load_template(args.template) if args.template else DEFAULT
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    if cmd == "doctor":
        return doctor(cwd)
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
    elif cmd == "worktree":
        with lock(b.meta):
            b.add_worktree(cwd, args.path, args.branch, not args.no_hydrate)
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
