"""守护测试：仓库里不允许出现真实 wxid / 群 id / 本机用户目录。

真实标识是调试时最容易漏进去的东西：贴一段线上日志到 fixture，测试是绿的，
但真实账号和群号就进了公开仓库。这里每次跑测试都会扫一遍仓库，出现 allowlist
（tests/leak_allowlist.txt）之外的 wxid / 群 id / 本机路径就失败。
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCANNER = REPO_ROOT / "tools" / "check_no_leaks.py"


class NoLeakedIdentifiersTest(unittest.TestCase):
    def test_repository_has_no_real_identifiers(self) -> None:
        self.assertTrue(SCANNER.exists(), f"缺少扫描脚本 {SCANNER}")
        proc = subprocess.run(
            [sys.executable, str(SCANNER)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(
            proc.returncode,
            0,
            "仓库里出现了疑似真实标识：\n" + (proc.stdout or "") + (proc.stderr or ""),
        )


if __name__ == "__main__":
    unittest.main()
