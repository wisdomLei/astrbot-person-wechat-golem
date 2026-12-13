#!/usr/bin/env python3
"""扫描仓库文本，拦截真实标识进入发布仓库。

检查三类东西：
1. wxid 账号 id（形如 `wxid_` 加一长串随机字符）——只允许 allowlist 里登记的占位符。
2. 群聊 id（形如「纯数字 + @chatroom」）——只允许 allowlist 里登记的占位符。
3. `C:\\Users\\<名字>` —— 本机用户目录路径，一律不允许。

用法：
    python tools/check_no_leaks.py            # 扫描工作区里已跟踪的文件
    python tools/check_no_leaks.py --staged   # 只扫描暂存区内容（pre-commit 用）
    python tools/check_no_leaks.py --all      # 工作区 + 暂存区都扫
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST_FILE = REPO_ROOT / "tests" / "leak_allowlist.txt"

PATTERNS = [
    # 前面紧跟字母数字下划线的是测试函数名（test_non_wxid_prefix_...），不算 id
    (re.compile(r"(?<![0-9A-Za-z_])wxid_[0-9A-Za-z_]+"), "wxid"),
    (re.compile(r"(?<![0-9])\d{6,}@chatroom"), "chatroom"),
    (re.compile(r"[A-Za-z]:[\\/]Users[\\/][0-9A-Za-z._-]+"), "user-path"),
]

BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip",
    ".gz", ".tar", ".exe", ".dll", ".so", ".dylib", ".woff", ".woff2",
    ".ttf", ".mp3", ".mp4", ".wav", ".ogg",
}


def load_allowlist() -> set[str]:
    if not ALLOWLIST_FILE.exists():
        return set()
    allowed: set[str] = set()
    for line in ALLOWLIST_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        allowed.add(line)
    return allowed


def _is_text(suffix: str) -> bool:
    return suffix.lower() not in BINARY_SUFFIXES


def tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
    ).stdout
    return [p for p in out.decode("utf-8", "replace").split("\0") if p]


def staged_files() -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
    ).stdout
    return [p for p in out.decode("utf-8", "replace").split("\0") if p]


def read_worktree(path: str) -> str | None:
    full = REPO_ROOT / path
    try:
        raw = full.read_bytes()
    except OSError:
        return None
    if b"\0" in raw[:8000]:
        return None
    return raw.decode("utf-8", "replace")


def read_staged(path: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", f":{path}"],
        cwd=REPO_ROOT,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    if b"\0" in proc.stdout[:8000]:
        return None
    return proc.stdout.decode("utf-8", "replace")


def scan(path: str, text: str, allowed: set[str]) -> list[tuple[str, int, str, str]]:
    hits: list[tuple[str, int, str, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for pattern, kind in PATTERNS:
            for match in pattern.finditer(line):
                token = match.group(0)
                if kind == "wxid" and token in allowed:
                    continue
                if kind == "chatroom" and token in allowed:
                    continue
                hits.append((path, lineno, kind, token))
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="拦截真实 wxid / 群 id / 本机路径")
    parser.add_argument("--staged", action="store_true", help="只扫描暂存区内容")
    parser.add_argument("--all", action="store_true", help="工作区与暂存区都扫描")
    args = parser.parse_args(argv)

    allowed = load_allowlist()
    hits: list[tuple[str, int, str, str]] = []

    if args.staged and not args.all:
        for path in staged_files():
            if not _is_text(os.path.splitext(path)[1]):
                continue
            text = read_staged(path)
            if text is not None:
                hits.extend(scan(path, text, allowed))
    else:
        for path in tracked_files():
            if not _is_text(os.path.splitext(path)[1]):
                continue
            text = read_worktree(path)
            if text is not None:
                hits.extend(scan(path, text, allowed))
        if args.all:
            for path in staged_files():
                if not _is_text(os.path.splitext(path)[1]):
                    continue
                text = read_staged(path)
                if text is not None:
                    hits.extend(scan(path, text, allowed))

    if hits:
        print("发现疑似真实标识（见 tests/leak_allowlist.txt 的占位符清单）：")
        for path, lineno, kind, token in hits:
            print(f"  {path}:{lineno}: [{kind}] {token}")
        print(f"\n共 {len(hits)} 处。真实值请替换成占位符；确属占位符的登记到 allowlist。")
        return 1

    print("敏感标识检查通过：没有发现 allowlist 之外的 wxid / 群 id / 本机用户路径。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
