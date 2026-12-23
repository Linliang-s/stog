"""Inspect just the local SVN metadata. No update or repository URL required."""
from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
from xml.etree import ElementTree as ET

from .common import Error, safe, svn

DEFAULT = {
    "exclude": [".DS_Store", ".idea/", ".vscode/", ".env", ".env.*",
                "*.p12", "*.pfx", "*.pem", "*.key", "id_rsa", "id_ed25519"],
    "include": [],
    "protect": [],
    "protect_changelists": ["out"],
    "local": [],
}

TEMPLATES = ("default", "spring-boot", "maven", "gradle", "node", "python")
SECRET_MARKERS = (
    b"BEGIN PRIVATE KEY", b"BEGIN RSA PRIVATE KEY", b"BEGIN OPENSSH PRIVATE KEY",
    b"BEGIN EC PRIVATE KEY", b"AKIA",
)
SECRET_NAMES = (
    "secret", "secrets", "credential", "credentials", "passwd", "password",
    ".jks", "keystore", "id_rsa", "id_ed25519",
)


def matches(name, patterns):
    for pat in patterns:
        if pat.endswith("/"):
            if (name + "/").startswith(pat):
                return True
        elif fnmatchcase(name if "/" in pat else name.split("/")[-1], pat):
            return True
    return False


class Rules:
    def __init__(self, path=None, data=None):
        if data is not None:
            user = data
        else:
            user = json.loads(path.read_text(encoding="utf8")) if path else {}
        if not isinstance(user, dict) or set(user) - DEFAULT.keys():
            raise Error("配置必须是 JSON 对象，只能包含 " + ", ".join(DEFAULT))
        self.data = {**DEFAULT, **user}
        for key, values in self.data.items():
            if not isinstance(values, list) or not all(
                isinstance(s, str) and s and not s.startswith("/") and ".." not in s.split("/")
                and not any(ord(c) < 32 for c in s)
                for s in values
            ):
                raise Error(f"无效配置 {key}，需要相对路径模式或名称数组")
        for name in self.data["local"]:
            if any(c in name for c in "*?[") or name.endswith("/"):
                raise Error("local 只接受具体文件路径")
        # A local file and its backups should never enter the snapshot.
        self.exclusions = list(self.data["exclude"])
        for name in self.data["local"]:
            self.exclusions.extend([name, name + ".*", name + "~"])

    def excluded(self, name):
        return matches(name, self.exclusions)

    def extra(self, name):
        return matches(name, self.data["include"])

    def protected(self, name, entry):
        return (matches(name, self.data["protect"]) or
                (entry and entry.group in self.data["protect_changelists"]))


def info(root):
    tree = ET.fromstring(svn(root, "info", "--xml", "."))
    path = Path(tree.findtext(".//wcroot-abspath")).resolve()
    return path, [tree.findtext(".//uuid"), tree.findtext(".//relative-url")]


@dataclass
class Entry:
    state: str
    group: str
    props: str


class Scan:
    def __init__(self, root, rules):
        self.root, self.rules = root, rules
        for name in rules.data["local"]:
            safe(root, name)
        tree = ET.fromstring(svn(root, "status", "--xml", "-v", "--no-ignore",
                                 "--ignore-externals", "."))
        self.entries = {}
        self.dirty = []
        self.files = set()
        self.extra = set()
        self.protected = set()
        revisions = set()
        for group in tree:
            for e in group.findall("entry"):
                name = e.get("path")
                item = e.find("wc-status")
                state = item.get("item")
                entry = Entry(state, group.get("name", ""), item.get("props"))
                self.entries[name] = entry
                rev = item.get("revision", "")
                if rev.isdigit():
                    revisions.add(int(rev))
                if (state in ("obstructed", "conflicted", "incomplete", "missing", "external")
                        or entry.props == "conflicted" or any(item.get(k) == "true" for k in
                        ("switched", "tree-conflicted", "wc-locked", "file-external"))):
                    raise Error(f"工作副本状态异常或包含外部/切换路径 {name} ({state})")
                if state in ("ignored", "unversioned"):
                    if state == "unversioned" and rules.data["include"]:
                        self._extras(name)
                    continue
                if state != "normal" or entry.props == "modified":
                    self.dirty.append(name)
                if name == "." or rules.excluded(name):
                    continue
                if rules.protected(name, entry):
                    self.protected.add(name)
                if state == "deleted":
                    continue
                path = safe(root, name)
                if path.is_file():
                    self.files.add(name)
        self.revision = "-".join(map(str, sorted({min(revisions), max(revisions)}))) if revisions else "?"
        self.files.update(self.extra)

    def _extras(self, name):
        # Walk only unversioned roots that can match an explicit include.
        def possible(p):
            return any("/" not in pat or pat.startswith(p + "/") or
                       (p + "/").startswith(pat) or any(c in pat for c in "*?[")
                       for pat in self.rules.data["include"])

        def visit(p):
            if self.rules.excluded(p):
                return
            path = self.root / p
            if path.is_symlink():
                if self.rules.extra(p):
                    raise Error(f"不支持符号链接 {p}")
                return
            if path.is_dir():
                if not possible(p) or any(os.path.lexists(path / d) for d in (".git", ".svn")):
                    return
                for child in path.iterdir():
                    visit(p + "/" + child.name)
            elif self.rules.extra(p) and safe(self.root, p).is_file():
                self.extra.add(p)
        visit(name)

    def check_sync(self):
        blocked = [n for n in self.dirty if not (
            n in self.protected and self.entries[n].state in ("normal", "modified")
            or self.rules.excluded(n) and self.entries[n].state in ("normal", "modified")
        )]
        if blocked:
            raise Error("请先在 SVN 审核并提交业务改动，或用 protect/local 明确指定本地文件\n"
                        + "\n".join(blocked[:20]))
        if not self.files:
            raise Error("过滤后没有可导入的文件")
        if svn(self.root, "propget", "--xml", "-R", "svn:externals", ".").count(b"<property"):
            raise Error("暂不支持 svn:externals，请选择独立的完整工作副本")

    def summary(self):
        print(f"SVN r{self.revision}  快照 {len(self.files)} 文件"
              f"（含本地只读 {len(self.extra)}）  保护 {len(self.protected)}  变更 {len(self.dirty)}")
        for name in sorted(self.dirty)[:25]:
            kind = ("排除" if self.rules.excluded(name) else
                    "保护" if name in self.protected else "变更")
            print(f"  {kind}  {name}")


def template_path(name):
    if name not in TEMPLATES:
        raise Error("未知模板 " + name + "，可用：" + ", ".join(TEMPLATES))
    if name == "default":
        return None
    return Path(__file__).resolve().parent / "templates" / f"{name}.json"


def load_template(name):
    path = template_path(name)
    if path is None:
        return dict(DEFAULT)
    if not path.is_file():
        raise Error(f"缺少模板文件 {path}")
    return json.loads(path.read_text(encoding="utf8"))


def looks_secret_name(name):
    lowered = name.casefold()
    base = lowered.split("/")[-1]
    return any(token in base for token in SECRET_NAMES)


def looks_secret_content(path):
    try:
        data = path.read_bytes()[:8192]
    except OSError:
        return False
    return any(marker in data for marker in SECRET_MARKERS)


def suspicious(root, names):
    hits = []
    for name in names:
        path = root / name
        if looks_secret_name(name) or (path.is_file() and looks_secret_content(path)):
            hits.append(name)
    return hits
