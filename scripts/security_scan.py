"""ENG-05 敏感信息扫描：发现疑似凭据时只报告位置与类型，不回显内容。"""

import re
import sys
from pathlib import Path

from yaml_io import REPO_ROOT

ROOT = REPO_ROOT

PLACEHOLDER_MARKERS = (
    "PLACEHOLDER",
    "NOT-REAL",
    "NOT_REAL",
    "NOT-A-REAL",
    "REAL-SECRET",
    "OLD-SECRET",
    "EXAMPLE",
    "CHANGEME",
    "CHANGE_ME",
    "YOUR_",
    "REDACTED",
    "DUMMY",
    "FAKE",
)
ANGLE_PLACEHOLDER_RE = re.compile(r"^<[^<>\s]+>$")

# (报告类型, 正则，首个捕获组为待判定的值；无捕获组时整段命中即报告)
PATTERNS = (
    ("私钥", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("GitHub Token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b")),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "疑似密钥赋值",
        re.compile(
            r"(?i)\b(?:password|passwd|pwd|passphrase|p12|secret|token|api[_-]?key|access[_-]?key)\b"
            r"['\"]?\s*[:=]\s*(?:\"([^\"]{8,})\"|'([^']{8,})'|([^\s'\"()、]{8,}))"
        ),
    ),
    (
        "订阅链接凭据",
        re.compile(
            r"(?i)https?://[^\s]*[?&](?:token|key|secret|sub|subscription|clash)=([^&\s]{8,})"
        ),
    ),
    (
        "Bearer Token",
        re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._~+/-]{20,}=*)"),
    ),
)

SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    "node_modules",
    ".memsearch",
}
TEXT_SUFFIXES = {
    ".py",
    ".yaml",
    ".yml",
    ".md",
    ".txt",
    ".json",
    ".toml",
    ".ini",
    ".cfg",
    ".sh",
    ".ps1",
    ".conf",
    ".env",
    ".pem",
    ".key",
    ".cmd",
    ".bat",
}
TEXT_NAMES = {
    ".gitignore",
    ".gitattributes",
    ".env",
    "CODEOWNERS",
    "Dockerfile",
    "Makefile",
}
MAX_SCAN_BYTES = 2_000_000


def _is_placeholder(value):
    text = value.strip()
    if ANGLE_PLACEHOLDER_RE.match(text):
        return True
    upper = text.upper()
    return any(marker in upper for marker in PLACEHOLDER_MARKERS)


def _captured_value(match, pattern):
    if not pattern.groups:
        return match.group(0)
    for group in match.groups():
        if group is not None:
            return group
    return match.group(0)


def scan_text(text, name="<text>"):
    """返回 ["路径:行号: 类型", ...]；不包含命中的具体内容。"""
    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        for label, pattern in PATTERNS:
            for match in pattern.finditer(line):
                value = _captured_value(match, pattern)
                if pattern.groups and _is_placeholder(value):
                    continue
                findings.append("%s:%d: %s" % (name, number, label))
    return findings


def _is_scannable(path):
    return (
        path.name in TEXT_NAMES
        or path.name.startswith(".env.")
        or path.suffix.lower() in TEXT_SUFFIXES
    )


def scan_repository(root=ROOT):
    """遍历仓库内文本文件，返回排序后的发现列表。"""
    root = Path(root)
    findings = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(
            part in SKIP_DIRS or part.startswith(".tmp_") for part in relative.parts
        ):
            continue
        if not _is_scannable(path):
            continue
        try:
            size = path.stat().st_size
            if size > MAX_SCAN_BYTES:
                print(
                    "跳过超大文件（%d 字节）：%s" % (size, relative.as_posix()),
                    file=sys.stderr,
                )
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        findings.extend(scan_text(text, relative.as_posix()))
    return sorted(findings)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    root = Path(argv[0]) if argv else ROOT
    findings = scan_repository(root)
    if findings:
        print("发现疑似敏感信息：", file=sys.stderr)
        for finding in findings:
            print("  " + finding, file=sys.stderr)
        return 1
    print("敏感信息扫描通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
