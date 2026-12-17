#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MCP 代码探索服务器

对齐 rootai 项目 rootai-tool 模块的代码分析工具链，提供 6 个工具：
1. list_repos: 列出可用仓库及当前分支
2. search_code: 在指定仓库搜索关键字（优先 ripgrep，回退 grep）
3. read_file: 读取仓库内文件内容（带行号、行范围）
4. list_branches: 列出仓库分支（按最近提交时间倒序）
5. get_current_branch: 获取当前分支、未提交改动、最近提交
6. find_branch_by_commit: 通过 commit hash 反查包含该提交的分支

安全：
- 只读操作，不修改任何仓库文件
- 路径沙箱：只允许访问配置的仓库目录，禁止 ../ 越界
- 敏感文件名拦截（.env / credentials / private key 等）
- 单次最多返回 200 行、搜索最多 30 条匹配

配置：server/code_explore_config.json（见底部模板），repos 数组列出允许访问的仓库。

依赖: pip install mcp

Author: FlyAIBox
Date: 2026.12.16
"""

import json
import logging
import os
import re
import subprocess
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from mcp.server.fastmcp import FastMCP

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

mcp = FastMCP("code-explore")

# ─── 配置 ────────────────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent / os.getenv("CODE_EXPLORE_CONFIG", "code_explore_config.json")

MAX_LINES_PER_CALL = 200
MAX_FILES = 15
MAX_TOTAL_MATCHES = 30
EXEC_TIMEOUT = 10

SENSITIVE_FILENAMES = {
    ".env", ".env.local", ".env.production", ".env.development",
    "credentials.json", "credentials.yaml", "credentials.yml",
    "id_rsa", "id_ed25519", "id_ecdsa",
    ".htpasswd", ".netrc", "shadow", "passwd",
}

SENSITIVE_EXTENSIONS = {
    ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore",
}

RG_CANDIDATES = [
    "/opt/homebrew/bin/rg",
    "/usr/local/bin/rg",
    "/usr/bin/rg",
    "/home/linuxbrew/.linuxbrew/bin/rg",
]


def load_config() -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        logger.warning("未找到配置文件 %s，请参考模板创建", CONFIG_PATH)
        return {}
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return raw
    except Exception as e:
        logger.error("配置文件解析失败 %s: %s", CONFIG_PATH, e)
        return {}


_config = load_config()


def _repos() -> List[Dict[str, Any]]:
    return _config.get("repos", []) or []


def _find_repo(name: Optional[str]) -> Optional[Dict[str, Any]]:
    repos = _repos()
    if name is None:
        return repos[0] if len(repos) == 1 else None
    for r in repos:
        if str(r.get("name", "")).lower() == name.lower():
            return r
    return None


# ─── ripgrep 探测 ───────────────────────────────────────────────────────

def _detect_rg() -> Optional[str]:
    configured = _config.get("rg_binary")
    if configured and os.path.isfile(configured) and os.access(configured, os.X_OK):
        return configured
    for p in RG_CANDIDATES:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    if shutil.which("rg"):
        return "rg"
    return None


_rg_binary = _detect_rg()


# ─── 安全 ──────────────────────────────────────────────────────────────

def _validate_path(repo: Dict[str, Any], rel_path: str) -> Tuple[Optional[Path], Optional[str]]:
    repo_root = Path(repo["path"]).resolve()
    if not repo_root.is_dir():
        return None, f"仓库路径不存在: {repo_root}"

    resolved = (repo_root / rel_path).resolve()
    if not str(resolved).startswith(str(repo_root)):
        return None, "路径不能跳出仓库目录（禁止 ../）"

    filename = resolved.name.lower()
    if filename in SENSITIVE_FILENAMES:
        return None, f"文件 {filename} 属于敏感文件，禁止读取"
    ext = resolved.suffix.lower()
    if ext in SENSITIVE_EXTENSIONS:
        return None, f"扩展名 {ext} 属于敏感文件类型，禁止读取"

    return resolved, None


def _exec(cwd: Path, cmd: List[str], timeout: int = EXEC_TIMEOUT) -> Tuple[int, str, str]:
    try:
        r = subprocess.run(
            cmd, cwd=str(cwd),
            capture_output=True, text=True,
            timeout=timeout
        )
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "执行超时"
    except Exception as e:
        return -2, "", str(e)


# ─── 工具 ────────────────────────────────────────────────────────────────

@mcp.tool()
def list_repos() -> str:
    """
    列出可用的代码仓库及其当前分支。
    不确定仓库名时先调用此工具。

    返回:
        仓库清单（name / description / 当前分支 / 是否有未提交改动）
    """
    repos = _repos()
    if not repos:
        return "❌ 未配置仓库，请先填写 server/code_explore_config.json"

    lines = [f"可用仓库共 {len(repos)} 个:\n"]
    for repo in repos:
        name = repo.get("name", "?")
        desc = repo.get("description", "")
        path = Path(repo.get("path", ""))

        branch = None
        dirty = False
        if path.is_dir():
            code, stdout, _ = _exec(path, ["git", "rev-parse", "--abbrev-ref", "HEAD"], 5)
            if code == 0:
                branch = stdout.strip()
                code2, stdout2, _ = _exec(path, ["git", "status", "--porcelain"], 5)
                dirty = code2 == 0 and bool(stdout2.strip())
        lines.append(f"- name: {name}")
        if desc:
            lines.append(f"  description: {desc}")
        lines.append(f"  currentBranch: {branch or '(非 git 仓库或路径不存在)'}")
        if dirty:
            lines.append("  ⚠️ 工作区有未提交改动")
        lines.append("")
    return "\n".join(lines).strip()


@mcp.tool()
def search_code(keyword: str, repo: str, file_pattern: str = None) -> str:
    """
    在指定代码仓库中搜索关键字，返回匹配的文件路径 + 行号 + 代码片段（最多 30 条匹配 / 15 个文件）。
    用于快速定位方法、类、错误信息的实现位置。
    **强烈建议每次都传 file_pattern 缩小范围**（如 *.java、*Controller.java），否则结果可能过多。

    参数:
        keyword: 要搜索的关键字，如方法名、类名、错误信息片段
        repo: 仓库名，对应 list_repos 返回的 name
        file_pattern: 文件名 glob，如 *.java、*Controller.java（可选）

    返回:
        按文件分组的匹配结果

    示例:
        - search_code("AgentLoop", "rootai", "*.java")
        - search_code("search_code", "rootai")
    """
    if not keyword or not keyword.strip():
        return "错误: keyword 不能为空"

    repo_cfg = _find_repo(repo)
    if repo_cfg is None:
        available = [r.get("name") for r in _repos()]
        return f"错误: 未知仓库 {repo}。可用仓库: {available}"

    repo_path = Path(repo_cfg["path"]).resolve()
    if not repo_path.is_dir():
        return f"错误: 仓库路径不存在 {repo_path}"

    # 获取当前分支
    code, stdout, _ = _exec(repo_path, ["git", "rev-parse", "--abbrev-ref", "HEAD"], 5)
    branch = stdout.strip() if code == 0 else "unknown"

    if _rg_binary:
        exit_code, out, err = _run_ripgrep(repo_path, keyword, file_pattern)
    else:
        exit_code, out, err = _run_grep(repo_path, keyword, file_pattern)

    if exit_code == 1 and not out.strip():
        return f"在仓库 {repo}（分支 {branch}）中未找到关键字 \"{keyword}\""

    if exit_code == -1:
        return (f"搜索超时（>{EXEC_TIMEOUT}s）：keyword=\"{keyword}\" 范围过宽。"
                f"请加 file_pattern（如 *.java、*Controller.java）或使用更具体的关键字后重试。")

    if exit_code != 0 and exit_code != 1:
        return f"错误: 搜索命令执行失败 (exit={exit_code}): {err.strip()}"

    return _format_search_output(repo, branch, keyword, out)


def _run_ripgrep(repo_path: Path, keyword: str, file_pattern: Optional[str]) -> Tuple[int, str, str]:
    cmd = [
        _rg_binary,
        "--line-number",
        "--no-heading",
        "--color=never",
        "--max-count=8",
        "--max-columns=160",
    ]
    if file_pattern:
        cmd.extend(["-g", file_pattern])
    cmd.extend(["--", keyword, "."])
    return _exec(repo_path, cmd)


def _run_grep(repo_path: Path, keyword: str, file_pattern: Optional[str]) -> Tuple[int, str, str]:
    cmd = [
        "grep", "-rnI",
        "--exclude-dir=.git",
        "--exclude-dir=target",
        "--exclude-dir=node_modules",
        "--exclude-dir=build",
        "--exclude-dir=.idea",
        "--exclude-dir=__pycache__",
    ]
    if file_pattern:
        cmd.append(f"--include={file_pattern}")
    cmd.extend(["-e", keyword, "."])
    return _exec(repo_path, cmd, timeout=60)


def _format_search_output(repo_name: str, branch: str, keyword: str, output: str) -> str:
    lines = output.split("\n")
    sb = []
    sb.append(f"仓库: {repo_name} | 分支: {branch} | 关键字: {keyword}"
              f" | 后端: {'ripgrep' if _rg_binary else 'grep'}")
    sb.append("---")

    file_count = 0
    match_count = 0
    last_file = None

    for line in lines:
        if not line.strip() or line == "--":
            continue
        first_sep = line.find(":")
        if first_sep < 0:
            continue
        file_name = line[:first_sep]
        if file_name.startswith("./"):
            file_name = file_name[2:]

        if file_name != last_file:
            if file_count >= MAX_FILES:
                sb.append("... 还有更多匹配文件，建议缩小关键字或加 file_pattern 过滤")
                break
            if last_file is not None:
                sb.append("")
            file_count += 1
            last_file = file_name
            sb.append(f"📄 {file_name}")

        rest = line[first_sep + 1:]
        sb.append(f"   {rest}")
        match_count += 1
        if match_count >= MAX_TOTAL_MATCHES:
            sb.append(f"... 匹配已达上限 {MAX_TOTAL_MATCHES} 条，建议缩小关键字")
            break

    sb.append("---")
    sb.append(f"共 {file_count} 个文件，{match_count} 条匹配。")
    return "\n".join(sb)


@mcp.tool()
def read_file(path: str, repo: str, start_line: int = None, end_line: int = None) -> str:
    """
    读取仓库内文件内容，返回带行号的文本。
    path 为仓库相对路径（如 search_code 返回的路径，不要以 / 开头）。
    start_line/end_line 可指定行范围，单次最多返回 200 行（请优先用 search_code 定位再精读）。

    参数:
        path: 仓库相对路径，如 src/main/java/.../UserService.java
        repo: 仓库名，对应 list_repos 返回的 name
        start_line: 起始行号（可选，从 1 开始）
        end_line: 结束行号（可选）

    返回:
        带行号的文件内容

    示例:
        - read_file("pom.xml", "rootai")
        - read_file("rootai-agent/src/main/java/com/hytech/ai/agent/AgentLoop.java", "rootai", 1, 50)
    """
    if not path or not path.strip():
        return "错误: path 不能为空"

    if path.startswith("/"):
        return "错误: path 应为仓库相对路径（不要以 / 开头），请配合 repo 参数使用"

    repo_cfg = _find_repo(repo)
    if repo_cfg is None:
        available = [r.get("name") for r in _repos()]
        return f"错误: 未知仓库 {repo}。可用仓库: {available}"

    resolved, err = _validate_path(repo_cfg, path)
    if err:
        return f"错误: {err}"

    if not resolved.exists():
        return f"错误: 文件不存在 {path}"
    if not resolved.is_file():
        return f"错误: 不是普通文件 {path}"

    try:
        lines = resolved.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return f"错误: 文件不是 UTF-8 文本（可能是二进制文件）"
    except Exception as e:
        return f"错误: 读取文件失败 {e}"

    from_line = max(1, start_line) if start_line else 1
    requested_to = min(len(lines), end_line) if end_line else len(lines)
    truncated = (requested_to - from_line + 1) > MAX_LINES_PER_CALL
    to_line = from_line + MAX_LINES_PER_CALL - 1 if truncated else requested_to

    sb = [f"文件: {path}"]
    sb.append(f"所属仓库: {repo}")
    sb.append(f"总行数: {len(lines)}, 返回: {from_line}-{to_line}")
    sb.append("---")
    for i in range(from_line, to_line + 1):
        if i <= len(lines):
            sb.append(f"{i:5d} | {lines[i - 1]}")

    if truncated:
        sb.append("---")
        sb.append(
            f"⚠️ 已截断：本次仅返回 {from_line}-{to_line} 行（单次上限 {MAX_LINES_PER_CALL} 行）。"
            f"文件还有 {to_line + 1}-{requested_to} 行未返回。"
            f"如需续读，请再次调用 read_file 并设 start_line={to_line + 1}"
        )
    return "\n".join(sb)


@mcp.tool()
def list_branches(repo: str, keyword: str = None, limit: int = 50) -> str:
    """
    列出指定仓库的分支（本地 + 远程，按最近提交时间倒序）。
    可选 keyword 模糊匹配。需要分析特定分支前先用此工具确认分支名。

    参数:
        repo: 仓库名（对应 list_repos 返回的 name）
        keyword: 分支名包含此关键字才返回（可选，不区分大小写）
        limit: 最多返回多少个分支（默认 50）

    返回:
        分支列表（名称、最近提交时间、作者、提交信息）

    示例:
        - list_branches("rootai")
        - list_branches("rootai", keyword="feature")
    """
    repo_cfg = _find_repo(repo)
    if repo_cfg is None:
        available = [r.get("name") for r in _repos()]
        return f"错误: 未知仓库 {repo}。可用仓库: {available}"

    repo_path = Path(repo_cfg["path"]).resolve()
    if not repo_path.is_dir():
        return f"错误: 仓库路径不存在 {repo_path}"

    exit_code, stdout, stderr = _exec(repo_path, [
        "git", "for-each-ref",
        "--sort=-committerdate",
        "--format=%(refname:short)|%(committerdate:iso8601)|%(authorname)|%(subject)",
        "refs/heads", "refs/remotes"
    ])
    if exit_code != 0:
        return f"错误: 列出分支失败: {stderr.strip()}"

    rows = []
    kw_lower = keyword.lower() if keyword else None
    for line in stdout.split("\n"):
        if not line.strip():
            continue
        parts = line.split("|", 3)
        if not parts:
            continue
        name = parts[0].strip()
        if name.endswith("/HEAD"):
            continue
        if kw_lower and kw_lower not in name.lower():
            continue
        rows.append(parts)
        if len(rows) >= limit:
            break

    sb = [f"仓库: {repo}"]
    if keyword:
        sb[-1] += f" | 关键字: {keyword}"
    sb[-1] += f" | 共返回 {len(rows)} 个分支"
    sb.append("---")
    if not rows:
        sb.append("（无匹配分支）")
        return "\n".join(sb)

    for parts in rows:
        name = parts[0].strip()
        date = parts[1].strip() if len(parts) > 1 else ""
        author = parts[2].strip() if len(parts) > 2 else ""
        subject = parts[3].strip() if len(parts) > 3 else ""
        sb.append(f"- {name}")
        detail = f"    {date} | {author}"
        if subject:
            detail += f" | {subject}"
        sb.append(detail)
    return "\n".join(sb)


@mcp.tool()
def get_current_branch(repo: str) -> str:
    """
    查询指定仓库的当前分支、是否有未提交改动、最近 5 次提交。
    用于确认当前分析的代码版本。

    参数:
        repo: 仓库名（对应 list_repos 返回的 name）

    返回:
        分支状态和最近提交信息

    示例:
        - get_current_branch("rootai")
    """
    repo_cfg = _find_repo(repo)
    if repo_cfg is None:
        available = [r.get("name") for r in _repos()]
        return f"错误: 未知仓库 {repo}。可用仓库: {available}"

    repo_path = Path(repo_cfg["path"]).resolve()
    if not repo_path.is_dir():
        return f"错误: 仓库路径不存在 {repo_path}"

    # 当前分支
    code, stdout, _ = _exec(repo_path, ["git", "rev-parse", "--abbrev-ref", "HEAD"], 5)
    if code != 0:
        return f"错误: {repo} 不是 git 仓库"
    branch = stdout.strip()

    # 未提交改动
    code2, stdout2, _ = _exec(repo_path, ["git", "status", "--porcelain"], 5)
    dirty = code2 == 0 and bool(stdout2.strip())

    # 最近 5 次提交
    code3, stdout3, _ = _exec(repo_path, [
        "git", "log", "--oneline", "--no-decorate", "-5"
    ], 5)
    commits = [line.strip() for line in stdout3.strip().split("\n") if line.strip()] if code3 == 0 else []

    sb = [
        f"仓库: {repo}",
        f"路径: {repo_path}",
        f"当前分支: {branch}",
        f"未提交改动: {'有 ⚠️' if dirty else '无'}",
        "最近 5 次提交:",
    ]
    if commits:
        for c in commits:
            sb.append(f"  {c}")
    else:
        sb.append("  （无）")
    return "\n".join(sb)


@mcp.tool()
def find_branch_by_commit(repo: str, commit: str, limit: int = 20) -> str:
    """
    通过 commit hash 反查包含该提交的分支列表。
    适用场景：日志里出现 git commit/build version 等线索，需要确定该代码版本属于哪个分支。
    返回的分支可直接用于 search_code 等工具进一步分析。

    参数:
        repo: 仓库名（对应 list_repos 返回的 name）
        commit: commit hash（短格式 7+ 位 / 完整 40 位都行）
        limit: 最多返回多少个分支（默认 20）

    返回:
        包含该 commit 的分支列表

    示例:
        - find_branch_by_commit("rootai", "8f7040a")
    """
    if not commit or not commit.strip():
        return "错误: commit 参数不能为空"

    if not re.match(r"^[0-9a-fA-F]{4,40}$", commit):
        return f"错误: commit 必须是 4-40 位十六进制 hash，收到: {commit}"

    repo_cfg = _find_repo(repo)
    if repo_cfg is None:
        available = [r.get("name") for r in _repos()]
        return f"错误: 未知仓库 {repo}。可用仓库: {available}"

    repo_path = Path(repo_cfg["path"]).resolve()
    if not repo_path.is_dir():
        return f"错误: 仓库路径不存在 {repo_path}"

    # 确认 commit 存在
    code, stdout, _ = _exec(repo_path, ["git", "cat-file", "-t", commit], 5)
    if code != 0 or stdout.strip() != "commit":
        return (f"❌ commit `{commit}` 在仓库 {repo} 中不存在或不是 commit 对象。\n"
                "可能原因：\n"
                "  1. hash 错误（请核对日志原文）\n"
                "  2. 该 commit 所在分支已被 force-push 覆盖\n"
                "  3. 远程新分支未 fetch")

    # 反查分支
    code2, stdout2, stderr2 = _exec(repo_path, [
        "git", "branch", "--contains", commit, "-a"
    ])
    if code2 != 0:
        return f"错误: git branch --contains 失败: {stderr2.strip()}"

    branches = []
    for raw in stdout2.split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("* ") or line.startswith("+ "):
            line = line[2:]
        if line.startswith("(HEAD detached"):
            continue
        if line.endswith("/HEAD") or "origin/HEAD ->" in line:
            continue
        if line.startswith("remotes/"):
            line = line[len("remotes/"):]
        if line not in branches:
            branches.append(line)
        if len(branches) >= limit:
            break

    sb = [f"commit {commit} 出现在 {len(branches)} 个分支中（仓库: {repo}）", "---"]
    if not branches:
        sb.append("（commit 存在但没有任何分支包含它，可能是悬挂提交 / reflog 残留）")
        return "\n".join(sb)
    for b in branches:
        sb.append(f"- {b}")
    sb.append("")
    sb.append("建议：选最贴合场景的分支传给 search_code 进一步分析。")
    return "\n".join(sb)


# ─── 启动 ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logger.info("正在启动 MCP 代码探索服务器...")
    logger.info("配置文件: %s", CONFIG_PATH)
    repos = _repos()
    if repos:
        logger.info("已配置仓库: %s", [r.get("name") for r in repos])
    else:
        logger.warning("未配置任何仓库，请先填写 code_explore_config.json")
    logger.info("ripgrep: %s", _rg_binary or "未检测到，将使用 grep 回退")
    logger.info("提供工具:")
    logger.info("  - list_repos: 列出可用仓库")
    logger.info("  - search_code: 搜索代码关键字")
    logger.info("  - read_file: 读取文件内容")
    logger.info("  - list_branches: 列出分支")
    logger.info("  - get_current_branch: 获取当前分支信息")
    logger.info("  - find_branch_by_commit: 通过 commit 反查分支")
    logger.info("使用 Ctrl+C 停止服务器\n")

    mcp.run(transport='stdio')
