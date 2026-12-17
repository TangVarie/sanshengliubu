"""公开仓的守卫:代码、文档、SQL 里不写完整 UUID(项目 id、行 id 这类)。

要按项目登记的东西(比如判定影子的品类)走可选环境变量,见 pipeline/config.py 的
JUDGE_PROJECT_CATEGORY_OVERRIDES。测试目录不扫(那里只有合成数据)。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_SKIP_DIRS = {".git", "tests", "__pycache__"}


def _repo_files() -> list[Path]:
    """仓里跟踪的文件(git ls-files); 没有 git 时退回遍历目录。"""
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True,
                             timeout=30).stdout
        files = [ROOT / p for p in out.decode("utf-8", "replace").split("\0") if p]
        if files:
            return files
    except (OSError, subprocess.SubprocessError):
        pass
    return [p for p in ROOT.rglob("*") if p.is_file()]


def test_no_full_uuid_outside_tests():
    hits = []
    for path in _repo_files():
        rel = path.relative_to(ROOT)
        if _SKIP_DIRS.intersection(rel.parts) or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue                                    # 二进制文件
        for n, line in enumerate(text.splitlines(), 1):
            if _UUID.search(line):
                hits.append(f"{rel}:{n}")
    assert not hits, f"公开仓里不写完整 UUID(改走可选环境变量 / 只留 8 位前缀): {hits}"
