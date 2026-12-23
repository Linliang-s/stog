"""Plan the entire changeset before touching the original working copy."""
from dataclasses import dataclass
import difflib
import json
import os
from pathlib import Path
import stat
import tempfile
import unicodedata
from typing import Optional

from .common import Error, atomic, git, peg, run, safe, svn


@dataclass
class Change:
    name: str
    before: Optional[bytes]
    after: Optional[bytes]
    mode: int
    merged: bool = False

    @property
    def action(self):
        if self.before is None:
            return "A"
        if self.after is None:
            return "D"
        return "M"

    def patch(self):
        old, new = self.before or b"", self.after or b""
        try:
            if b"\0" in old or b"\0" in new:
                raise UnicodeError()
            lines = difflib.unified_diff(old.decode().splitlines(True), new.decode().splitlines(True),
                                         "svn/" + self.name, "result/" + self.name)
            for line in lines:
                print(line.rstrip("\n"))
        except UnicodeError:
            print(f"  二进制或非 UTF-8 文件 ({len(old)} → {len(new)} bytes)")


def merge(root, current, base, incoming):
    if b"\0" in current or b"\0" in base or b"\0" in incoming:
        raise Error("二进制文件双方均有修改")
    with tempfile.TemporaryDirectory() as tmp:
        paths = [Path(tmp) / str(i) for i in range(3)]
        for path, data in zip(paths, (current, base, incoming)):
            path.write_bytes(data)
        r = run(root, "git", "merge-file", "-p", *map(str, paths), check=False)
        if r.returncode:
            raise Error("三方合并冲突，请手动处理")
        return r.stdout


def skip_reason(scan, guards, name):
    entry = scan.entries.get(name)
    if scan.rules.excluded(name) or scan.rules.protected(name, entry):
        return "已排除或受保护"
    if scan.rules.extra(name) and (not entry or entry.state in ("unversioned", "ignored")):
        return "本地附加文件"
    if name in guards:
        return "任务基线中的只读文件"
    return None


def plan_file(scan, repo, name, oldmode, newmode, oldoid, newoid):
    path = safe(scan.root, name)
    entry = scan.entries.get(name)
    normal = {"100644", "100755"}
    if oldmode not in normal | {"000000"} or newmode not in normal | {"000000"}:
        raise Error("不支持链接、子模块等特殊文件")
    if oldmode in normal and newmode in normal and oldmode != newmode:
        raise Error("请在 SVN 单独处理可执行权限变更")
    if path.exists() and not path.is_file():
        raise Error("目标不是普通文件")
    if entry and entry.state not in ("normal", "modified"):
        raise Error(f"已有 SVN 变更或未纳管文件 ({entry.state})")
    if path.exists() and not entry:
        raise Error("目标存在，未纳管或大小写冲突")
    current = path.read_bytes() if path.exists() else None
    base = git(repo, "cat-file", "blob", oldoid) if oldmode in normal else None
    incoming = git(repo, "cat-file", "blob", newoid) if newmode in normal else None
    if current == incoming:
        return "内容已一致"
    if current is not None and not (path.stat().st_mode & stat.S_IWUSR):
        raise Error("工作副本文件只读，请核对 SVN 锁和文件权限")
    merged = False
    if base is None:
        if current is not None:
            raise Error("双方新增了不同内容")
        for parent in Path(name).parents:
            node = scan.entries.get(parent.as_posix())
            if (scan.root / parent).exists() and (not node or node.state != "normal"):
                raise Error(f"父目录不受 SVN 正常管理 {parent}")
    elif current is None:
        raise Error("SVN 侧已删除或改名")
    elif incoming is None:
        if current != base or not entry or entry.state != "normal" or entry.props == "modified":
            raise Error("待删除文件在 SVN 侧有改动")
    elif current != base:
        incoming = merge(repo, current, base, incoming)
        if incoming == current:
            return "改动已包含"
        merged = True
    mode = stat.S_IMODE(path.stat().st_mode) if current is not None else (
        0o755 if newmode == "100755" else 0o644)
    return Change(name, current, incoming, mode, merged)


def changesets(repo, base, tip):
    parts = iter(git(repo, "diff", "--raw", "--find-renames", "--no-abbrev", "-z",
                     base, tip, "--").split(b"\0"))
    for header in parts:
        if not header:
            return
        oldmode, newmode, oldoid, newoid, status = header[1:].decode().split()
        name = os.fsdecode(next(parts))
        if status.startswith("R"):
            dest = os.fsdecode(next(parts))
            yield [(name, oldmode, "000000", oldoid, None),
                   (dest, "000000", newmode, None, newoid)]
        else:
            yield [(name, oldmode, newmode, oldoid, newoid)]


def plan(bridge, target, patch=False, *, previous=None, automatic=False):
    repo = bridge.repo
    tip = git(repo, "rev-parse", "--verify", "--end-of-options",
              target + "^{commit}").decode().strip()
    upstream = bridge.base()
    fork = git(repo, "merge-base", upstream, tip).decode().strip()
    base = fork
    if previous:
        # A task can keep accumulating commits across several SVN reviews.
        # Never replay already reviewed/reverted patches on the next poll.
        if git(repo, "merge-base", previous, tip).decode().strip() != previous:
            raise Error("监听分支历史已改写，请审核后改用新任务分支")
        if git(repo, "merge-base", previous, fork).decode().strip() != previous:
            if git(repo, "merge-base", upstream, previous).decode().strip() != fork:
                raise Error("监听分支合入了其他基线，请审核后改用新任务分支")
            base = previous
    print(f"已提交的改动  {base[:10]}..{tip[:10]}  →  {bridge.root}")
    guards = set(json.loads((bridge.meta / f"{fork}.json").read_text()))
    scan = bridge.scan()
    if automatic:
        scan.check_sync()
    changes = []
    failures = 0
    seen = set()
    for group in changesets(repo, base, tip):
        try:
            reasons = [skip_reason(scan, guards, row[0]) for row in group]
            if any(reasons):
                print("  -  " + " → ".join(repr(row[0]) for row in group)
                      + "  (" + next(r for r in reasons if r) + ")")
                continue
            for name, *metadata in group:
                key = unicodedata.normalize("NFC", name).casefold()
                if key in seen:
                    raise Error("大小写或 Unicode 文件名冲突")
                seen.add(key)
                result = plan_file(scan, repo, name, *metadata)
                if isinstance(result, str):
                    print(f"  -  {name}  ({result})")
                    continue
                changes.append(result)
                print(f"  {result.action}  {name}" + ("  (三方合并)" if result.merged else ""))
                if patch:
                    result.patch()
        except Error as err:
            print(f"  !  {name!r}  {err}")
            failures += 1
    if failures:
        raise Error(f"{failures} 处冲突，未写入任何文件")
    print(f"待回写 {len(changes)} 个文件")
    return changes


def execute(root, changes):
    # Only new nodes and clean deletions may be reverted. Never svn revert a
    # pre-existing modification. Keep the original bytes of edits in memory.
    undo = []
    try:
        for change in changes:
            path = safe(root, change.name)
            if (path.read_bytes() if path.exists() else None) != change.before:
                raise Error(f"预检后文件发生变化 {change.name}")
            if change.action == "A":
                for folder in reversed(path.parents):
                    if folder == root or root not in folder.parents or folder.exists():
                        continue
                    folder.mkdir()
                    undo.append((folder.rmdir, ()))
                    parent = peg(folder.relative_to(root).as_posix())
                    svn(root, "add", "--depth", "empty", "--", parent)
                    undo.append((svn, (root, "revert", "--depth", "empty", "--", parent)))
                with path.open("xb") as stream:
                    undo.append((path.unlink, ()))
                    stream.write(change.after)
                path.chmod(change.mode)
                svn(root, "add", "--", peg(change.name))
                undo.append((svn, (root, "revert", "--", peg(change.name))))
            elif change.action == "D":
                svn(root, "delete", "--", peg(change.name))
                undo.append((svn, (root, "revert", "--", peg(change.name))))
            else:
                atomic(path, change.after, change.mode)
                undo.append((atomic, (path, change.before, change.mode)))
    except (OSError, Error, KeyboardInterrupt) as err:
        problems = []
        for fn, args in reversed(undo):
            try:
                fn(*args)
            except (OSError, Error) as cause:
                problems.append(str(cause))
        message = "回滚异常，请检查 svn status\n" + "\n".join(problems) if problems else "已尝试撤销本次写入，请核对 svn status"
        raise Error(f"回写失败 {err}\n{message}") from err
    print("回写完成。请在 SVN 检查 diff 和新增/删除状态，尚未提交。")
