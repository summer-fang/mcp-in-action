#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MCP 数据库查询服务器（直连 MySQL）

对齐 rootai 项目 DbQueryMcpController / DbQueryExecutor 的思路：直连 MySQL（不走 Archery），
提供 3 个工具：
1. <prefix>_list_tables: 列出可查询的库和表
2. <prefix>_describe_table: 查看一张表的字段、类型、注释、是否脱敏、索引
3. <prefix>_query: 执行只读 SELECT，返回 Markdown 表格

安全（简化版沙箱，对齐 rootai 的关键拦截）：
- 只允许单条 SELECT，拦截 INSERT/UPDATE/DELETE/DDL、INTO OUTFILE、FOR UPDATE 等
- 必须带 WHERE 条件（表配置了 skip_where_check=true 的小表除外）
- 行数上限（默认 50，硬上限 100）
- 敏感字段自动拦截（password/token/secret/密钥 等）
- 配置里标记 mask 的字段，结果按类型脱敏
- 每个会话查询次数限额

配置：server/db_query_config.json（见 db_query_config.example.json 模板），密码支持 ${ENV_VAR} 引用。

依赖: pip install pymysql

Author: FlyAIBox
Date: 2026.12.15
"""

import json
import logging
import os
import re
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from mcp.server.fastmcp import FastMCP

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# 初始化 FastMCP 服务器
mcp = FastMCP("db-query")

# ─── 配置 ────────────────────────────────────────────────────────────────

# 配置文件路径（可用环境变量 DB_QUERY_CONFIG 覆盖）
CONFIG_PATH = Path(__file__).parent / os.getenv("DB_QUERY_CONFIG", "db_query_config.json")

# 行数硬上限（对齐 rootai PolicySqlValidator.MAX_LIMIT）
MAX_LIMIT = 100

# 每个会话查询次数限额窗口（秒，对齐 rootai SessionQuota.WINDOW_MS）
QUOTA_WINDOW_SECONDS = 3600


def _expand_env(value: Any) -> Any:
    """递归把配置里的 ${ENV_VAR} 替换为环境变量值。"""
    if isinstance(value, str):
        def repl(m):
            return os.environ.get(m.group(1), "")
        return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", repl, value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


def load_config() -> Dict[str, Any]:
    """加载配置文件；不存在或解析失败时返回空配置（工具仍注册，调用时返回友好错误）。"""
    if not CONFIG_PATH.exists():
        logger.warning("未找到配置文件 %s，请参考 db_query_config.example.json 创建", CONFIG_PATH)
        return {}
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return _expand_env(raw)
    except Exception as e:
        logger.error("配置文件解析失败 %s: %s", CONFIG_PATH, e)
        return {}


_config = load_config()


def _prefix() -> str:
    p = str(_config.get("tool_prefix", "db")).strip() or "db"
    return re.sub(r"[^A-Za-z0-9_]+", "_", p).strip("_") or "db"


# 工具名前缀：在 import 时根据配置确定一次（装饰器需要字符串，不能用 lambda）
PREFIX = _prefix()


def _max_rows() -> int:
    return max(1, min(int(_config.get("max_rows", 50)), MAX_LIMIT))


def _query_timeout() -> int:
    return max(1, int(_config.get("query_timeout_seconds", 10)))


def _max_queries() -> int:
    return max(1, int(_config.get("max_queries_per_session", 30)))


def _max_cell_chars() -> int:
    return max(1, int(_config.get("max_cell_chars", 500)))


def _env_label() -> str:
    return str(_config.get("env_label", PREFIX.upper()))


def _databases() -> List[Dict[str, Any]]:
    return _config.get("databases", []) or []


def _find_database(name: Optional[str]) -> Optional[Dict[str, Any]]:
    dbs = _databases()
    if name is None:
        return dbs[0] if len(dbs) == 1 else None
    for d in dbs:
        if str(d.get("alias", "")).lower() == name.lower():
            return d
    return None


def _find_table(db: Dict[str, Any], table: str) -> Optional[Dict[str, Any]]:
    for t in db.get("tables", []) or []:
        if str(t.get("name", "")).lower() == table.lower():
            return t
    return None


# ─── 脱敏（对齐 rootai ResultMasker） ─────────────────────────────────────

class ResultMasker:
    """按类型脱敏，保留的部分够排查用：有没有值、号段、域名、国家 / 城市等。"""

    @staticmethod
    def mask(value: str, mask_type: str) -> str:
        if value is None or mask_type is None:
            return value
        v = str(value).strip()
        if not v:
            return value
        if mask_type == "phone":
            return ResultMasker._keep(v, 3, 4)
        if mask_type == "email":
            return ResultMasker._email(v)
        if mask_type == "id_no":
            return ResultMasker._keep(v, 4, 4)
        if mask_type == "bank_card":
            return ResultMasker._bank_card(v)
        if mask_type == "name":
            return ResultMasker._name(v)
        if mask_type == "address":
            return ResultMasker._address(v)
        if mask_type == "birthday":
            return (v[:4] + "-**-**") if len(v) >= 4 else "****"
        if mask_type == "ip":
            return ResultMasker._ip(v)
        # default
        return ResultMasker._keep(v, 1, 1)

    @staticmethod
    def _keep(v: str, head: int, tail: int) -> str:
        if len(v) <= head + tail:
            return "*" * max(2, len(v))
        mid = max(4, len(v) - head - tail)
        return v[:head] + "*" * mid + v[-tail:]

    @staticmethod
    def _email(v: str) -> str:
        at = v.rfind("@")
        if at <= 0:
            return ResultMasker._keep(v, 1, 1)
        local = v[:at]
        head = local[:1] if len(local) <= 2 else local[:2]
        return head + "***" + v[at:]

    @staticmethod
    def _bank_card(v: str) -> str:
        digits = re.sub(r"\s", "", v)
        if len(digits) <= 8:
            return ResultMasker._keep(digits, 1, 1)
        return digits[:4] + " **** **** " + digits[-4:]

    @staticmethod
    def _name(v: str) -> str:
        sp = v.find(" ")
        if sp > 0:
            return v[0] + "***" + v[sp:]
        return v[0] + "*" * max(1, len(v) - 1)

    @staticmethod
    def _address(v: str) -> str:
        cut = -1
        for i, c in enumerate(v):
            if c in (",", "，", " "):
                cut = i
                break
        if cut <= 0:
            return "***" if len(v) <= 3 else v[:3] + "***"
        return v[:cut] + " ***"

    @staticmethod
    def _ip(v: str) -> str:
        parts = v.split(".")
        if len(parts) == 4:
            return parts[0] + "." + parts[1] + ".*.*"
        first = v.find(":", v.find(":") + 1)
        if first > 0:
            return v[:first] + ":*"
        return ResultMasker._keep(v, 1, 1)


# ─── 敏感字段拦截（对齐 rootai SensitiveColumnRules.FORBIDDEN） ───────────

FORBIDDEN_KEYWORDS = [
    "password", "passwd", "pwd", "salt", "secret", "token", "private_key", "privatekey",
    "otp", "mfa", "cvv", "密码", "密钥", "令牌",
]

# 只读拦截：这些关键字一旦作为标识符出现即拒绝（写/DDL/文件/DoS）
DANGEROUS_KEYWORDS = {
    # 写 / DDL
    "insert", "update", "delete", "drop", "alter", "create", "truncate", "rename", "replace",
    "grant", "revoke", "lock", "unlock", "call", "load", "do", "handler", "begin", "commit",
    "rollback", "set", "use", "show", "explain", "describe", "analyze", "optimize", "repair",
    "flush", "reset", "kill", "shutdown", "prepare", "execute", "deallocate", "merge",
    # SELECT 内的危险（文件读取 / DoS / 越权）
    "into", "outfile", "dumpfile", "load_file", "loadfile", "sleep", "benchmark",
    "get_lock", "release_lock", "is_free_lock", "master_pos_wait",
    "sys_exec", "sys_eval", "sys_get", "sys_set",
}


# ─── SQL 沙箱（简化版） ──────────────────────────────────────────────────

def _tokenize(sql: str) -> List[Tuple[str, str]]:
    """简单 SQL 扫描器：去注释、剥离字符串字面量，返回 (kind, value) 列表。
    kind ∈ {ident, string, num, op}。"""
    tokens: List[Tuple[str, str]] = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c.isspace():
            i += 1
            continue
        if c == '#' or (c == '-' and i + 1 < n and sql[i + 1] == '-'):
            while i < n and sql[i] != '\n':
                i += 1
            continue
        if c == '/' and i + 1 < n and sql[i + 1] == '*':
            j = sql.find('*/', i + 2)
            i = (j + 2) if j != -1 else n
            continue
        if c in "'\"":
            q = c
            j = i + 1
            while j < n:
                if sql[j] == '\\':
                    j += 2
                    continue
                if sql[j] == q:
                    if j + 1 < n and sql[j + 1] == q:
                        j += 2
                        continue
                    break
                j += 1
            tokens.append(("string", sql[i:j + 1]))
            i = j + 1
            continue
        if c.isdigit() or (c == '.' and i + 1 < n and sql[i + 1].isdigit()):
            j = i
            while j < n and (sql[j].isalnum() or sql[j] in "._"):
                j += 1
            tokens.append(("num", sql[i:j]))
            i = j
            continue
        if c == '`':
            j = sql.find('`', i + 1)
            j = n if j == -1 else j
            tokens.append(("ident", sql[i + 1:j]))
            i = j + 1
            continue
        if c.isalpha() or c == '_':
            j = i
            while j < n and (sql[j].isalnum() or sql[j] in "_$"):
                j += 1
            tokens.append(("ident", sql[i:j]))
            i = j
            continue
        tokens.append(("op", c))
        i += 1
    return tokens


def _validate_sql(sql: str, db: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """校验并改写 SQL。返回 (executable_sql, None) 或 (None, 错误信息)。"""
    if sql is None or not sql.strip():
        return None, "SQL 不能为空"

    tokens = _tokenize(sql)
    idents = [v for k, v in tokens if k == "ident"]
    if not idents:
        return None, "SQL 不能为空"

    # 只允许单条语句：去掉注释/字符串后，除了结尾分号外不能再有分号
    stripped_sql = _strip_strings_comments(sql).strip()
    if stripped_sql.endswith(";"):
        stripped_sql = stripped_sql[:-1].rstrip()
    if ";" in stripped_sql:
        return None, "只允许单条 SELECT 语句"

    # 首关键字必须是 SELECT
    if idents[0].lower() != "select":
        return None, "只允许 SELECT 语句，禁止 INSERT/UPDATE/DELETE/DDL"

    # 危险关键字（精确匹配）
    for ident in idents:
        if ident.lower() in DANGEROUS_KEYWORDS:
            return None, f"SQL 包含禁止的关键字: {ident}"

    # 敏感字段（contains 匹配，对齐 rootai）
    for ident in idents:
        il = ident.lower()
        for k in FORBIDDEN_KEYWORDS:
            if k in il:
                return None, f"字段 {ident} 属于密码/密钥/令牌类敏感字段，禁止查询"

    # 必须带 WHERE（引用的小表都 skip_where_check 时豁免）
    has_where = any(i.lower() == "where" for i in idents)
    if not has_where:
        tables = _extract_from_tables(tokens)
        all_skip = bool(tables) and all(_table_skip_where(db, t) for t in tables)
        if not all_skip:
            return None, "查询必须带 WHERE 条件，按用户 ID、单号等索引字段精确定位，不要全表扫描"

    # 包一层 LIMIT（既补 LIMIT 又裁剪超限，对齐 rootai 的 applyLimit）
    executable = f"SELECT * FROM ({sql.rstrip(';').rstrip()}) AS _mcp_q LIMIT {_max_rows()}"
    return executable, None


def _strip_strings_comments(sql: str) -> str:
    """去掉注释和字符串字面量，用于检测多语句。"""
    out = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c == '#' or (c == '-' and i + 1 < n and sql[i + 1] == '-'):
            while i < n and sql[i] != '\n':
                i += 1
            continue
        if c == '/' and i + 1 < n and sql[i + 1] == '*':
            j = sql.find('*/', i + 2)
            i = (j + 2) if j != -1 else n
            continue
        if c in "'\"":
            q = c
            j = i + 1
            while j < n:
                if sql[j] == '\\':
                    j += 2
                    continue
                if sql[j] == q:
                    if j + 1 < n and sql[j + 1] == q:
                        j += 2
                        continue
                    break
                j += 1
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _extract_from_tables(tokens: List[Tuple[str, str]]) -> List[str]:
    """提取 FROM / JOIN 后面的表名（简化：跳过子查询括号场景）。"""
    tables = []
    idents = [(k, v) for k, v in tokens if k == "ident"]
    for idx, (k, v) in enumerate(idents):
        if v.lower() in ("from", "join"):
            # 下一个 ident 若紧邻且不是关键字，当作表名/别名
            if idx + 1 < len(idents):
                tables.append(idents[idx + 1][1])
    return tables


def _table_skip_where(db: Dict[str, Any], table_name: str) -> bool:
    t = _find_table(db, table_name)
    return bool(t and t.get("skip_where_check"))


# ─── 会话配额（对齐 rootai SessionQuota） ────────────────────────────────

_quota_lock = threading.Lock()
_quota_start = 0.0
_quota_count = 0


def _quota_acquire(limit: int) -> bool:
    """占用一次查询额度；超过返回 False。窗口 1 小时。"""
    global _quota_start, _quota_count
    now = time.time()
    with _quota_lock:
        if now - _quota_start > QUOTA_WINDOW_SECONDS:
            _quota_start = now
            _quota_count = 0
        if _quota_count >= limit:
            return False
        _quota_count += 1
        return True


# ─── 结果渲染（对齐 rootai DbQueryExecutor.render） ───────────────────────

def _escape(s: str) -> str:
    return s.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _cell(value, mask: Optional[str], max_chars: int) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (bytes, bytearray)):
        s = f"(二进制 {len(value)} 字节)"
    else:
        s = str(value)
    if mask:
        s = ResultMasker.mask(s, mask)
    if len(s) > max_chars:
        s = s[:max_chars] + f"…（共 {len(s)} 字符，已截断）"
    return _escape(s)


def _render_table(db: Dict[str, Any], column_labels: List[str], rows: List[List[Any]]) -> str:
    """渲染 Markdown 表格，按列名应用脱敏。"""
    # 列名 -> mask 类型（优先匹配被查询表，否则全局匹配同名列）
    mask_map = {}
    tables = db.get("tables", []) or []
    for t in tables:
        for c in t.get("columns", []) or []:
            if c.get("mask"):
                mask_map.setdefault(str(c["name"]).lower(), c["mask"])

    headers = column_labels
    max_chars = _max_cell_chars()
    sb = [f"【{_env_label()} · {db.get('alias', '?')}】"]
    if not rows:
        sb.append("查询结果为空（0 行）")
        return "\n".join(sb)
    sb.append(f"共 {len(rows)} 行")
    if len(rows) >= _max_rows():
        sb.append(f"（已达上限 {_max_rows()} 行，结果可能不完整，请加条件缩小范围）")

    masked_cols = [h for h in headers if mask_map.get(h.lower())]
    if masked_cols:
        sb.append("脱敏列：" + "、".join(masked_cols))

    sb.append("")
    sb.append("| " + " | ".join(_escape(h) for h in headers) + " |")
    sb.append("|" + " --- |" * len(headers))
    for row in rows:
        cells = [_cell(row[i] if i < len(row) else None, mask_map.get(headers[i].lower()), max_chars)
                 for i in range(len(headers))]
        sb.append("| " + " | ".join(cells) + " |")
    return "\n".join(sb)


# ─── 工具 ────────────────────────────────────────────────────────────────

@mcp.tool(name=f"{PREFIX}_list_tables")
def list_tables(database: str = None) -> str:
    """
    列出可查询的库和表（只含配置文件里已开放的白名单）。

    参数:
        database: 库名（alias，可选），不传则列出全部库

    返回:
        库和表的清单

    示例:
        - list_tables()
        - list_tables("uc")
    """
    dbs = _databases()
    if not dbs:
        return "❌ 未配置数据库，请先填写 server/db_query_config.json（参考 db_query_config.example.json）"

    wanted = None
    if database is not None:
        wanted = _find_database(database)
        if wanted is None:
            return f"库 {database} 不存在或未开放。可查询的库: {[d.get('alias') for d in dbs]}"
    selected = [wanted] if wanted else dbs

    lines = []
    for db in selected:
        head = f"## {db.get('alias')}"
        if db.get("description"):
            head += f" — {db['description']}"
        lines.append(head)
        tables = db.get("tables", []) or []
        if not tables:
            lines.append("（没有开放任何表）\n")
            continue
        for t in tables:
            item = f"- {t.get('name')}"
            if t.get("comment"):
                item += f"：{t['comment']}"
            item += f"（{len(t.get('columns', []) or [])} 个字段"
            if t.get("skip_where_check"):
                item += "，小表免 WHERE"
            item += "）"
            lines.append(item)
        lines.append("")
    return "\n".join(lines).strip()


@mcp.tool(name=f"{PREFIX}_describe_table")
def describe_table(database: str, table: str) -> str:
    """
    查看一张表可查询的字段、类型、注释、是否脱敏，以及索引。写 SQL 前先看，不要猜字段名。

    参数:
        database: 库名（alias），取自 list_tables
        table: 表名

    返回:
        字段清单（Markdown 表格）和索引

    示例:
        - describe_table("uc", "t_user")
    """
    dbs = _databases()
    if not dbs:
        return "❌ 未配置数据库，请先填写 server/db_query_config.json（参考 db_query_config.example.json）"

    db = _find_database(database)
    if db is None:
        return f"库 {database} 不存在或未开放。可查询的库: {[d.get('alias') for d in dbs]}"

    t = _find_table(db, table)
    if t is None:
        available = [x.get("name") for x in db.get("tables", []) or []]
        return f"表 {table} 不在白名单内（或未开放），可查询的表: {available}"

    lines = [f"## {db.get('alias')}.{t.get('name')}"]
    if t.get("comment"):
        lines[-1] += f" — {t['comment']}"
    if t.get("skip_where_check"):
        lines.append("小表，查询可以不带 WHERE")

    cols = t.get("columns", []) or []
    lines.append("\n| 字段 | 类型 | 注释 | 脱敏 |\n| --- | --- | --- | --- |")
    for c in cols:
        mask = c.get("mask")
        lines.append(f"| {c.get('name', '')} | {c.get('type', '')} | "
                     f"{_escape(str(c.get('comment', '')))} | "
                     f"{'是（' + mask + '）' if mask else ''} |")

    indexes = t.get("indexes", []) or []
    if indexes:
        lines.append("\n索引（WHERE 条件优先用这些字段）：")
        for idx in indexes:
            lines.append(f"- {idx}")
    return "\n".join(lines)


@mcp.tool(name=f"{PREFIX}_query")
def query(database: str, sql: str) -> str:
    """
    执行只读 SELECT，返回 Markdown 表格。

    规则：
    - 只读，只能 SELECT；
    - 必须带 WHERE 条件，按用户 ID、单号等索引字段精确定位；
    - 每次最多返回 50 行；
    - 敏感字段（密码/密钥/token 等）禁止查询；
    - 配置里标记脱敏的字段结果会按类型打码。

    参数:
        database: 库名（alias），取自 list_tables
        sql: 一条 SELECT 语句

    返回:
        Markdown 表格结果

    示例:
        - query("uc", "SELECT id, mobile, created_at FROM t_user WHERE id = 1001")
    """
    try:
        dbs = _databases()
        if not dbs:
            return "❌ 未配置数据库，请先填写 server/db_query_config.json（参考 db_query_config.example.json）"

        db = _find_database(database)
        if db is None:
            return f"库 {database} 不存在或未开放。可查询的库: {[d.get('alias') for d in dbs]}"

        if not _quota_acquire(_max_queries()):
            return f"本会话查询次数已达上限（{_max_queries()} 次），请根据已有结果分析，不要继续试错"

        # 沙箱校验
        executable, err = _validate_sql(sql, db)
        if err is not None:
            return f"❌ {err}"

        # 执行
        import pymysql
        try:
            conn = _get_connection(db)
        except Exception as e:
            return f"❌ 数据库连接失败: {e}"

        try:
            with conn.cursor() as cursor:
                cursor.execute(executable)
                if cursor.description is None:
                    return "✅ 执行成功（无结果集）"
                labels = [d[0] for d in cursor.description]
                rows = cursor.fetchall()
            # 连接交给连接池管理，不在这里关
            return _render_table(db, labels, rows)
        except Exception as e:
            logger.error("查询失败 db=%s sql=%s err=%s", db.get('alias'), sql, e)
            return f"❌ 查询执行失败: {e}"
    except Exception as e:
        logger.error(f"query 出错: {e}", exc_info=True)
        return f"❌ 出错: {str(e)}"


# ─── 连接管理（懒加载，按 db alias 缓存） ────────────────────────────────

_conn_lock = threading.Lock()
_connections: Dict[str, Any] = {}


def _get_connection(db: Dict[str, Any]):
    """获取（或建立）数据库连接。按 alias 缓存，连接失败时重建。"""
    import pymysql
    key = db.get("alias", "?")
    with _conn_lock:
        conn = _connections.get(key)
        if conn is not None:
            try:
                conn.ping(reconnect=False)
                return conn
            except Exception:
                _connections.pop(key, None)

        host = db.get("host")
        port = int(db.get("port", 3306))
        user = db.get("username")
        password = db.get("password", "")
        schema = db.get("schema")
        if not host or not user or not schema:
            raise ValueError(f"库 {key} 的连接信息不完整（host/username/schema 必填）")

        timeout = _query_timeout()
        conn = pymysql.connect(
            host=host, port=port, user=user, password=password, database=schema,
            charset="utf8mb4",
            connect_timeout=5,
            read_timeout=timeout + 2,
            write_timeout=timeout + 2,
            autocommit=True,
        )
        _connections[key] = conn
        logger.info("已连接数据库 %s (%s:%s/%s)", key, host, port, schema)
        return conn


# ─── 启动 ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logger.info("正在启动 MCP 数据库查询服务器（直连 MySQL）...")
    logger.info("配置文件: %s", CONFIG_PATH)
    if _databases():
        logger.info("已配置库: %s", [d.get("alias") for d in _databases()])
    else:
        logger.warning("未配置任何数据库，请先填写 db_query_config.json")
    logger.info("提供工具:")
    logger.info("  - %s_list_tables: 列出库和表", PREFIX)
    logger.info("  - %s_describe_table: 查看表字段", PREFIX)
    logger.info("  - %s_query: 执行只读 SELECT", PREFIX)
    logger.info("使用 Ctrl+C 停止服务器\n")

    mcp.run(transport='stdio')
