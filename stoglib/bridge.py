"""Manage a linear Git snapshot branch, independent of task branches."""
import json
import os
from pathlib import Path
import shutil
import tempfile
from xml.etree import ElementTree as ET

from .common import Error, atomic, git, lock, run, safe, save, svn
from .source import Rules, Scan, info, suspicious


def default_repo(root):
    return root.with_name(root.name + "-git")


def registry_path():
    return Path.home() / ".config" / "stog" / "mirrors.json"


def read_registry():
    path = registry_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def register_mirror(root, repo):
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = read_registry()
    data[str(root)] = str(repo)
    save(path, data)


def source_root(repo):
    path = repo / ".git/stog/source.json"
    if not path.is_file():
        return None
    try:
        return Path(json.loads(path.read_text(encoding="utf8"))["root"]).resolve()
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        return None


def mirror_for_svn(root):
    registered = read_registry().get(str(root))
    if registered:
        repo = Path(registered)
        if source_root(repo) == root:
            return repo
    candidate = default_repo(root)
    if source_root(candidate) == root:
        return candidate
    try:
        children = list(root.parent.iterdir())
    except OSError:
        children = []
    for child in children:
        if source_root(child) == root:
            return child
    return candidate


def svn_wc_root(cwd):
    current = cwd.resolve()
    for candidate in (current, *current.parents):
        if not (candidate / ".svn").is_dir():
            continue
        probe = run(candidate, "svn", "info", "--xml", ".", check=False)
        if probe.returncode:
            return None
        try:
            tree = ET.fromstring(probe.stdout)
        except ET.ParseError:
            return None
        path = tree.findtext(".//wcroot-abspath")
        return Path(path).resolve() if path else None
    return None


def locate(cwd):
    result = run(cwd, "git", "rev-parse", "--git-common-dir", check=False)
    if result.returncode == 0:
        meta = (cwd / os.fsdecode(result.stdout.rstrip(b"\n"))).resolve() / "stog"
        if (meta / "source.json").exists():
            return meta.parent.parent
    root = svn_wc_root(cwd)
    if root is not None:
        return mirror_for_svn(root)
    raise Error("未找到 stog 项目，请用 stog -C <Git 主仓库或工作树> 指定")


class Bridge:
    def __init__(self, repo):
        self.repo = repo
        self.meta = repo / ".git/stog"
        if not (self.meta / "source.json").is_file():
            raise Error(f"尚未初始化 {repo}，请使用 stog init")
        source = json.loads((self.meta / "source.json").read_text())
        self.root = Path(source["root"])
        self.identity = source["identity"]
        self.config = self.meta / "config.json"

    def scan(self):
        if info(self.root) != (self.root, self.identity):
            raise Error("SVN 工作副本的路径、仓库标识或分支已改变")
        return Scan(self.root, Rules(self.config))

    def base(self):
        return git(self.repo, "rev-parse", "--verify", "refs/stog/base").decode().strip()

    def status(self):
        scan, base = self.scan(), self.base()
        print(f"SVN   {self.root}\nGit   {self.repo}\n基线  {base[:10]}")
        scan.summary()
        tracked = git(self.repo, "ls-tree", "-rz", "--name-only", base).split(b"\0")
        previous = {os.fsdecode(p) for p in tracked if p}
        # Compare raw working-copy files without using or refreshing the main index.
        with tempfile.TemporaryDirectory(dir=self.meta) as temp:
            env = {"GIT_DIR": str(self.repo / ".git"), "GIT_INDEX_FILE": str(Path(temp) / "index"),
                   "GIT_WORK_TREE": str(self.root)}
            git(self.root, "read-tree", base, env=env)
            changed = git(self.root, "diff", "--no-renames", "--no-ext-diff", "--no-textconv",
                          "--name-only", "-z", base, "--", env=env).split(b"\0")
        edited = {os.fsdecode(p) for p in changed if p} & scan.files & previous
        delta = [("A", scan.files - previous), ("D", previous - scan.files), ("M", edited)]
        print("SVN 工作副本相对 Git 基线  " + "  ".join(f"{k} {len(v)}" for k, v in delta))
        for kind, paths in delta:
            ordered = sorted(paths)
            for name in ordered[:15]:
                print(f"  {kind}  {name}")
            if len(ordered) > 15:
                print(f"  {kind}  … 还有 {len(ordered) - 15} 个")
        print(git(self.repo, "worktree", "list").decode().rstrip())
        try:
            self.check_main()
        except Error as err:
            print(f"注意  {err}")

    def check_main(self):
        if (git(self.repo, "symbolic-ref", "--short", "HEAD").strip() != b"main"
                or git(self.repo, "rev-parse", "HEAD").decode().strip() != self.base()
                or git(self.repo, "status", "--porcelain", "-z", "--untracked-files=all")):
            raise Error("main 是受管快照，需保持干净且指向 stog 基线。请先保存改动到任务分支。")

    def record_guards(self, oid, scan):
        # Preserve read-only paths for tasks forked before a config/changelist change.
        path = self.meta / f"{oid}.json"
        protected = set(json.loads(path.read_text())) if path.exists() else set()
        save(path, sorted(protected | scan.protected | scan.extra))

    def ignores(self, rules):
        path = self.repo / ".git/info/exclude"
        begin, end = "# stog begin\n", "# stog end\n"
        text = path.read_text(encoding="utf8") if path.exists() else ""
        if begin in text:
            before, block = text.split(begin, 1)
            if end not in block:
                raise Error(f"缺少 stog end 标记，请检查 {path}")
            text = before + block.split(end, 1)[1]
        lines = [(("/" if "/" in pat else "") + pat) for pat in rules.exclusions]
        atomic(path, (text.rstrip() + "\n" + begin + "\n".join(lines) + "\n" + end).encode())

    def snapshot(self, scan, initial=False):
        self.ignores(scan.rules)
        # Build a private index directly from the allowlist; never git add the SVN directory.
        with tempfile.TemporaryDirectory(dir=self.meta) as temp:
            env = {"GIT_DIR": str(self.repo / ".git"), "GIT_INDEX_FILE": str(Path(temp) / "index"),
                   "GIT_WORK_TREE": str(self.root), "GIT_LITERAL_PATHSPECS": "1"}
            git(self.root, "read-tree", "--empty", env=env)
            names = b"".join(os.fsencode(p) + b"\0" for p in sorted(scan.files))
            git(self.root, "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
                env=env, data=names)
            staged = git(self.root, "ls-files", "-s", "-z", env=env).split(b"\0")[:-1]
            if (len(staged) != len(scan.files) or any(
                    not row.startswith((b"100644 ", b"100755 ")) for row in staged)):
                raise Error("快照中含有不支持的文件或文件名冲突")
            tree = git(self.root, "write-tree", env=env).decode().strip()

        parents = []
        if not initial:
            self.check_main()
            if git(self.repo, "rev-parse", "HEAD^{tree}").decode().strip() == tree:
                self.record_guards(self.base(), scan)
                self.prune_guards()
                print("快照内容没有变化")
                return
            parents = ["-p", self.base()]
        author = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
                  for key, value in (("NAME", "stog"), ("EMAIL", "stog@localhost"))}
        oid = git(self.repo, "commit-tree", tree, *parents, "-m",
                  f"SVN working copy r{scan.revision}", env=author).decode().strip()
        self.record_guards(oid, scan)
        if initial:
            git(self.repo, "reset", "--mixed", oid)
            git(self.repo, "checkout-index", "--all")
        else:
            git(self.repo, "merge", "--ff-only", "--no-overwrite-ignore", oid)
        git(self.repo, "update-ref", "refs/stog/base", oid, *parents[1:])
        self.prune_guards()
        print(f"main 已同步至 {oid[:10]}  {self.repo}")

    def prune_guards(self):
        keep = {self.base()}
        refs = git(self.repo, "for-each-ref", "--format=%(objectname)", "refs/heads").decode().split()
        listing = git(self.repo, "worktree", "list", "--porcelain").decode()
        for line in listing.splitlines():
            if line.startswith("HEAD "):
                refs.append(line.split()[1])
        for oid in refs:
            try:
                keep.add(git(self.repo, "merge-base", self.base(), oid).decode().strip())
            except Error:
                continue
        for path in self.meta.glob("*.json"):
            stem = path.stem
            if (len(stem) == 40 and all(c in "0123456789abcdef" for c in stem)
                    and stem not in keep):
                path.unlink()

    def pull(self, local, *, automatic=False, cache=None):
        self.check_main()
        scan = self.scan()
        scan.check_sync()
        if not local:
            print("正在更新 SVN 工作副本…", flush=True)
            options = ["--non-interactive"] if automatic else []
            print(svn(self.root, "update", *options, "--ignore-externals", "--accept", "postpone",
                      ".").decode(errors="replace").strip())
            scan = self.scan()
            scan.check_sync()
        if cache is not None:
            # Avoid re-hashing an unchanged project every poll. Cache only in
            # memory, keyed by the managed baseline and current selection.
            signature = {}
            for name in scan.files:
                s = (self.root / name).stat()
                signature[name] = (s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            key = (signature, scan.rules.data, scan.extra, scan.protected)
            if cache.get("last") == (self.base(), key):
                print(f"SVN r{scan.revision}  文件未变化")
                return scan.revision
        scan.summary()
        self.snapshot(scan)
        if cache is not None:
            cache["last"] = (self.base(), key)
        return scan.revision

    def hydrate(self, cwd, dry_run):
        rules = Rules(self.config)
        root = Path(os.fsdecode(git(cwd, "rev-parse", "--show-toplevel").rstrip(b"\n")))
        if locate(root) != self.repo:
            raise Error("当前目录不属于此 Git 镜像")
        for name in rules.data["local"]:
            src, dst = safe(self.root, name), safe(root, name)
            if not src.is_file():
                raise Error(f"缺少本地配置 {name}")
            if dst.exists():
                print(f"已存在，保留  {name}")
                continue
            if run(root, "git", "check-ignore", "-q", "--", name, check=False).returncode:
                raise Error(f"本地配置尚未被 Git 忽略，请检查 .git/info/exclude  {name}")
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                with src.open("rb") as f, dst.open("xb") as out:
                    os.chmod(dst, 0o600)
                    shutil.copyfileobj(f, out)
            print(("预览" if dry_run else "复制") + f"  {name}")

    def add_worktree(self, cwd, dest, branch, hydrate):
        path = (cwd / dest).resolve()
        if path.exists():
            raise Error(f"目标已存在 {path}")
        name = branch or path.name
        if name == "main" or name.startswith("-"):
            raise Error("请使用任务分支名，不能使用 main")
        git(self.repo, "check-ref-format", "refs/heads/" + name)
        exists = run(self.repo, "git", "show-ref", "--verify", "--quiet",
                     "refs/heads/" + name, check=False)
        if exists.returncode == 0:
            git(self.repo, "worktree", "add", str(path), name)
        else:
            git(self.repo, "worktree", "add", "-b", name, str(path), "main")
        print(f"工作树  {path}  分支 {name}")
        if hydrate:
            self.hydrate(path, dry_run=False)
        print("请在该工作树中开发，保持镜像主目录的 main 干净。")


def warn_suspicious(scan):
    hits = suspicious(scan.root, sorted(scan.files))
    if not hits:
        return
    print("注意  以下导入文件可能含有密钥或本地凭据，请确认过滤规则：")
    for name in hits[:20]:
        print(f"  可疑  {name}")
    if len(hits) > 20:
        print(f"  可疑  … 还有 {len(hits) - 20} 个")


def init(cwd, args):
    src = (cwd / args.source).resolve()
    root, identity = info(src)
    if root != src:
        raise Error(f"请指定 SVN 工作副本根目录 {root}")
    repo = (cwd / args.dest).resolve() if args.dest else default_repo(root)
    if repo == root or root in repo.parents or repo in root.parents:
        raise Error("Git 镜像与 SVN 工作副本必须是独立目录")
    rules = Rules(args.config, data=getattr(args, "rules", None))
    scan = Scan(root, rules)
    scan.summary()
    if args.list:
        for name in sorted(scan.files):
            kind = "本地只读" if name in scan.extra else "保护" if name in scan.protected else "纳管"
            print(f"  {kind}  {name}")
    warn_suspicious(scan)
    scan.check_sync()
    print(f"目标  {repo}")
    if args.dry_run:
        print("仅预览，未创建 Git 仓库")
        return
    if repo.exists():
        raise Error("目标已存在，请指定一个新目录")
    repo.mkdir(parents=True)
    try:
        git(repo, "init", "-b", "main")
        meta = repo / ".git/stog"
        meta.mkdir(mode=0o700)
        save(meta / "source.json", {"root": str(root), "identity": identity})
        save(meta / "config.json", rules.data)
        git(repo, "config", "core.autocrlf", "false")
        # Preserve the bytes in this working copy, even with global Git filters.
        atomic(repo / ".git/info/attributes", b"* -text -filter -ident -working-tree-encoding\n")
        bridge = Bridge(repo)
        with lock(meta):
            bridge.snapshot(scan, initial=True)
        register_mirror(root, repo)
    except Exception:
        shutil.rmtree(repo, ignore_errors=True)
        raise
    print("请在任务分支或工作树中开发，保持 main 干净。")
