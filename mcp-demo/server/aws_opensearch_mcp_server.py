#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MCP OpenSearch 日志查询服务器（多系统支持）

提供日志查询工具：
1. search_aws_logs: 在 OpenSearch 中搜索日志
2. search_aws_logs_by_time: 指定时间范围搜索日志

支持多系统认证：
- crm: 使用用户名密码认证（HTTPBasicAuth）
- alpha/uat/prod (bts): 使用固定 AK/SK + STS AssumeRole + SigV4 认证（无需浏览器、无 cookies）

Author: FlyAIBox
Date: 2026.04.24（2026.12.15 新增 SigV4 认证）
"""

import os
import sys
import json
import asyncio
import logging
import requests
import traceback
import threading
from pathlib import Path
from typing import Optional, Dict, Any
from requests.auth import HTTPBasicAuth
from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# 加载 .env 文件中的环境变量
dotenv_path = Path(__file__).resolve().parents[1] / '.env'
load_dotenv(dotenv_path)

# 初始化 FastMCP 服务器
mcp = FastMCP("opensearch-logs")

# 多系统环境配置
# auth_type: "sigv4" 固定 AK/SK + SigV4；"cookie" SSO cookies；"password" 用户名密码
ENV_CONFIG = {
    "uat": {
        "name": "BTS UAT测试环境 (Uat)",
        "base_url": "https://search-ops-log-uat-hd4smt5lrsjtmbw2jxrd6k7mci.aos.us-east-1.on.aws",
        "auth_type": "sigv4",
        "region": "us-east-1",
        "role_arn": "arn:aws:iam::105340476933:role/uat-opensearch-api-readonly-role",
        "access_key_id": "AKIARRBWIDYCWH5P3BDG",
        "secret_access_key_env": "AWS_OPENSEARCH_UAT_SK",
    },
    "alpha": {
        "name": "BTS Alpha测试环境 (Alpha)",
        "base_url": "https://search-ops-log-alpha-swcyckhzgta27vf7coznkw4k44.ap-southeast-1.es.amazonaws.com",
        "auth_type": "sigv4",
        "region": "ap-southeast-1",
        "role_arn": "arn:aws:iam::987409327700:role/alpha-opensearch-api-readonly-role",
        "access_key_id": "AKIA6LZROUZKFFV7AC77",
        "secret_access_key_env": "AWS_OPENSEARCH_ALPHA_SK",
    },
    "prod": {
        "name": "BTS 线上环境 (Prod)",
        "base_url": "https://search-ops-log-prod-xqytgli2pwcl6yfaqeew3363gi.us-east-1.es.amazonaws.com",
        "auth_type": "sigv4",
        "region": "us-east-1",
        "role_arn": "arn:aws:iam::977099025788:role/prod-opensearch-api-readonly-role",
        "access_key_id": "AKIA6G75D5V6FLAL5NAK",
        "secret_access_key_env": "AWS_OPENSEARCH_PROD_SK",
    },
    "crm": {
        "name": "CRM 环境",
        "base_url": os.getenv("OPENSEARCH_BASE_URL", "https://opensearch.crm-prod.com"),
        "auth_type": "password",
        "username": os.getenv("OPENSEARCH_USERNAME"),
        "password": os.getenv("OPENSEARCH_PASSWORD"),
    },
}
DEFAULT_ENV = "alpha"


class OpenSearchClient:
    """OpenSearch 客户端（支持密码认证和 Cookie 认证）"""

    def __init__(self, base_url: str, cookies: Dict[str, str] = None,
                 username: str = None, password: str = None):
        self.base_url = base_url.rstrip('/')
        self.session = requests.Session()

        if username and password:
            self.session.auth = HTTPBasicAuth(username, password)
        elif cookies:
            self.session.cookies.update(cookies)

        self.session.headers.update({
            'osd-xsrf': 'true',
            'Content-Type': 'application/json'
        })

    def search(
        self,
        query: str,
        index_pattern: str = "*",
        size: int = 50,
        time_from: str = "now-1h",
        time_to: str = "now"
    ) -> Optional[Dict[str, Any]]:
        """
        搜索日志

        参数:
            query: 搜索查询字符串
            index_pattern: 索引模式
            size: 返回结果数量
            time_from: 开始时间
            time_to: 结束时间
        """
        url = f"{self.base_url}/_dashboards/internal/search/opensearch"

        payload = {
            "params": {
                "index": index_pattern,
                "body": {
                    "query": {
                        "bool": {
                            "must": [
                                {
                                    "query_string": {
                                        "query": query
                                    }
                                },
                                {
                                    "range": {
                                        "@timestamp": {
                                            "gte": time_from,
                                            "lte": time_to
                                        }
                                    }
                                }
                            ]
                        }
                    },
                    "size": size,
                    "sort": [{"@timestamp": {"order": "desc"}}]
                }
            }
        }

        try:
            logger.info(f"搜索日志: query={query}, index={index_pattern}")
            response = self.session.post(url, json=payload, timeout=30)

            logger.info(f"响应状态码: {response.status_code}")
            logger.info(f"响应 Content-Type: {response.headers.get('Content-Type')}")

            if response.status_code == 200:
                # 检查是否是 JSON 响应
                content_type = response.headers.get('Content-Type', '')
                if 'application/json' not in content_type:
                    logger.error(f"响应不是 JSON 格式，可能是登录页面。Content-Type: {content_type}")
                    logger.error(f"响应内容: {response.text[:1000]}")
                    return None

                try:
                    data = response.json()
                    hits = data.get('rawResponse', {}).get('hits', {}).get('hits', [])
                    logger.info(f"搜索成功，返回 {len(hits)} 条结果")
                    return data
                except json.JSONDecodeError as e:
                    logger.error(f"JSON 解析失败: {e}")
                    logger.error(f"响应内容: {response.text[:1000]}")
                    return None

            elif response.status_code == 401 or response.status_code == 403:
                logger.error("认证失败，请重新获取 cookies")
                logger.error(f"响应内容: {response.text[:1000]}")
                return None
            else:
                logger.error(f"请求失败: {response.status_code}")
                logger.error(f"响应内容: {response.text[:1000]}")
                return None

        except requests.exceptions.RequestException as e:
            logger.error(f"请求异常: {e}")
            return None
        except Exception as e:
            logger.error(f"搜索异常: {e}")
            logger.error(traceback.format_exc())
            return None


# 全局客户端实例（按环境懒加载）
_opensearch_clients = {}


# 导入 aws_opensearch_auto 的 get_cookies_only 和环境配置
from aws_opensearch_auto import get_cookies_only as _auto_get_cookies, ENV_CONFIG as _AUTO_ENV_CONFIG


def refresh_cookies(env: str = DEFAULT_ENV) -> bool:
    """
    自动获取 cookies（直接调用 Playwright 登录流程，非交互模式）。
    会弹出浏览器窗口完成 SSO 登录，登录成功后自动保存 cookies。
    """
    env_config = ENV_CONFIG.get(env, ENV_CONFIG[DEFAULT_ENV])
    if env_config.get("auth_type") != "cookie":
        return False

    cookies_file = env_config["cookies_file"]

    # 映射到 aws_opensearch_auto 的环境配置
    auto_env = _AUTO_ENV_CONFIG.get(env)
    if not auto_env:
        logger.error(f"aws_opensearch_auto 中未找到环境配置: {env}")
        return False

    try:
        logger.info("=" * 80)
        logger.info(f"检测到 cookies 不存在或过期，正在自动获取 [{env_config['name']}]...")
        logger.info("将打开浏览器完成 SSO 登录，请在浏览器中完成认证")
        logger.info("=" * 80)

        # asyncio.run() 不能在已有 event loop 中调用（MCP server 基于 asyncio），
        # 所以在新线程中启动独立 event loop 执行 Playwright 登录
        result_holder = [False]
        def _run_in_thread():
            try:
                asyncio.run(_auto_get_cookies(env=auto_env, interactive=False))
                result_holder[0] = True
            except Exception as e:
                logger.error(f"线程内获取 cookies 失败: {e}")
                logger.error(traceback.format_exc())

        t = threading.Thread(target=_run_in_thread)
        t.start()
        t.join(timeout=330)

        if not result_holder[0]:
            logger.error("获取 cookies 超时或失败")
            return False

        if cookies_file.exists():
            logger.info("Cookies 文件已生成，重新加载客户端...")
            return True
        else:
            logger.error("Cookies 文件未生成，SSO 登录可能未完成")
            return False

    except Exception as e:
        logger.error(f"自动获取 cookies 失败: {e}")
        logger.error(traceback.format_exc())
        return False


def reload_client(env: str = DEFAULT_ENV):
    """重新加载客户端（清除缓存）"""
    global _opensearch_clients
    _opensearch_clients.pop(env, None)


def get_opensearch_client(env: str = DEFAULT_ENV):
    """获取 OpenSearch 客户端实例（按 auth_type 分派）"""
    global _opensearch_clients
    if env not in _opensearch_clients:
        env_config = ENV_CONFIG.get(env, ENV_CONFIG[DEFAULT_ENV])
        base_url = env_config["base_url"]
        auth_type = env_config.get("auth_type", "cookie")

        if auth_type == "password":
            username = env_config.get("username")
            password = env_config.get("password")
            if not username or not password:
                raise ValueError(f"请在 .env 文件中配置 OPENSEARCH_USERNAME 和 OPENSEARCH_PASSWORD [{env_config['name']}]")
            _opensearch_clients[env] = OpenSearchClient(base_url, username=username, password=password)
            logger.info(f"已创建密码认证客户端 [{env_config['name']}]")
        elif auth_type == "sigv4":
            from aws_sigv4 import SigV4OpenSearchClient
            secret_key = os.getenv(env_config.get("secret_access_key_env", ""))
            if not secret_key:
                raise ValueError(
                    f"请在 .env 文件中配置 {env_config.get('secret_access_key_env')} "
                    f"[{env_config['name']}] 的 secret-access-key"
                )
            _opensearch_clients[env] = SigV4OpenSearchClient(
                endpoint=base_url,
                region=env_config["region"],
                role_arn=env_config["role_arn"],
                access_key_id=env_config["access_key_id"],
                secret_access_key=secret_key,
            )
            logger.info(f"已创建 SigV4 认证客户端 [{env_config['name']}]")
        else:
            cookies_file = env_config["cookies_file"]
            try:
                with open(cookies_file, 'r') as f:
                    cookies_list = json.load(f)
                    cookies = {cookie['name']: cookie['value'] for cookie in cookies_list}
                    logger.info(f"已从 {cookies_file} 加载 {len(cookies)} 个 cookies [{env_config['name']}]")
                    _opensearch_clients[env] = OpenSearchClient(base_url, cookies=cookies)
            except FileNotFoundError:
                raise ValueError(f"未找到 cookies 文件: {cookies_file}，请先运行 aws_opensearch_auto.py 获取 [{env_config['name']}] 的 cookies")
    return _opensearch_clients[env]


def _extract_hits(result: Dict[str, Any]):
    """
    从搜索结果中提取 (hits, total_value)。

    兼容两种响应结构：
    - Dashboards 代理（cookie/密码）：rawResponse.hits.hits
    - SigV4 直连：顶层 hits.hits
    """
    hits_obj = result.get('rawResponse', {}).get('hits') or result.get('hits', {})
    hits = hits_obj.get('hits', [])
    total = hits_obj.get('total', {})
    total_value = total.get('value', 0) if isinstance(total, dict) else (total or 0)
    return hits, total_value


def _acquire_client(env: str):
    """获取客户端；失败时返回 (None, 错误信息字符串)。"""
    try:
        return get_opensearch_client(env), None
    except ValueError as e:
        env_config = ENV_CONFIG.get(env, ENV_CONFIG[DEFAULT_ENV])
        auth_type = env_config.get("auth_type", "cookie")
        if auth_type == "password":
            return None, "配置错误: 请在 .env 文件中配置 OPENSEARCH_USERNAME 和 OPENSEARCH_PASSWORD"
        if auth_type == "sigv4":
            return None, f"配置错误: {e}"
        logger.warning(f"cookies 文件不存在，尝试自动刷新 [{env}]...")
        if refresh_cookies(env):
            reload_client(env)
            return get_opensearch_client(env), None
        return None, (
            f"配置错误: cookies 文件不存在且自动刷新失败\n"
            f"请手动运行以下命令获取 cookies：\n"
            f"python aws_opensearch_auto.py\n"
            f"然后重试搜索"
        )


def _do_search(env: str, client, **kwargs) -> Optional[Dict[str, Any]]:
    """执行搜索；失败时按认证类型给出提示或自动刷新重试。返回结果或 None。"""
    result = client.search(**kwargs)
    if result is not None:
        return result

    env_config = ENV_CONFIG.get(env, ENV_CONFIG[DEFAULT_ENV])
    auth_type = env_config.get("auth_type", "cookie")

    if auth_type == "password":
        return None
    if auth_type == "sigv4":
        logger.error(f"SigV4 搜索失败 [{env}]，请检查 AK/SK/role_arn 配置是否有效")
        return None

    # cookie 认证：自动刷新重试一次
    logger.warning(f"首次搜索失败，尝试自动刷新 cookies [{env}]...")
    if refresh_cookies(env):
        reload_client(env)
        return client.search(**kwargs)
    return None


def _fmt_failure(env: str, index_pattern: str, time_desc: str = "") -> str:
    """构造失败提示信息。"""
    env_config = ENV_CONFIG.get(env, ENV_CONFIG[DEFAULT_ENV])
    auth_type = env_config.get("auth_type", "cookie")
    if auth_type == "password":
        return (
            f"搜索失败\n"
            f"可能原因：\n"
            f"1. 用户名或密码错误，请检查 .env 配置\n"
            f"2. 网络连接问题\n"
            f"3. 索引模式不存在: {index_pattern}\n"
            f"4. OpenSearch 服务异常"
        )
    if auth_type == "sigv4":
        return (
            f"搜索失败\n"
            f"可能原因：\n"
            f"1. AK/SK 或 role_arn 配置错误，请检查 .env 中的 AWS_OPENSEARCH_*_SK\n"
            f"2. 网络连接问题\n"
            f"3. 索引模式不存在: {index_pattern}\n"
            f"4. OpenSearch 服务异常"
        )
    return (
        f"搜索失败且无法自动刷新 cookies{time_desc}\n"
        f"请手动运行以下命令获取 cookies：\n"
        f"python aws_opensearch_auto.py\n"
        f"然后重试搜索"
    )


@mcp.tool()
def search_aws_logs(
    query: str,
    index_pattern: str = "*bts-bigaccount*",
    hours_ago: int = 1,
    size: int = 20,
    env: str = "alpha"
) -> str:
    """
    在 OpenSearch 中搜索日志

    参数:
        query: 搜索关键词（支持 Lucene 查询语法，如 "ERROR", "exception", "traceId:abc123"）
        index_pattern: 索引模式，默认 "*bts-bigaccount*"
        hours_ago: 查询最近多少小时的日志，默认 1 小时
        size: 返回结果数量，默认 20（最大建议不超过 50）
        env: 环境选择: "crm" CRM系统（密码认证）, "alpha" BTS Alpha测试环境（默认，SigV4认证）, "uat" BTS UAT测试环境, "prod" BTS线上环境

    返回:
        格式化的日志搜索结果

    示例:
        - search_aws_logs("ERROR")
        - search_aws_logs("exception", index_pattern="*app*", hours_ago=2)
        - search_aws_logs("9a18bc0641e4444397e57f87007489bc", env="prod")
        - search_aws_logs("error OR exception", index_pattern="fluentd-app-*", env="crm")
    """
    try:
        client, err = _acquire_client(env)
        if err:
            return err

        # 计算时间范围
        time_from = f"now-{hours_ago}h"

        # 执行搜索
        result = _do_search(
            env, client,
            query=query,
            index_pattern=index_pattern,
            size=size,
            time_from=time_from
        )
        if result is None:
            return _fmt_failure(env, index_pattern)

        # 提取搜索结果
        hits, total_value = _extract_hits(result)

        if not hits:
            return (
                f"未找到匹配的日志\n"
                f"查询: {query}\n"
                f"索引: {index_pattern}\n"
                f"时间范围: 最近 {hours_ago} 小时"
            )

        # 格式化输出结果
        results = [f"✅ 找到 {total_value} 条匹配日志，显示前 {len(hits)} 条：\n"]
        results.append("=" * 80)

        for i, hit in enumerate(hits, 1):
            source = hit.get('_source', {})
            timestamp = source.get('@timestamp', '未知时间')

            # 尝试获取日志消息（字段名可能不同）
            message = (
                source.get('log') or
                source.get('message') or
                source.get('Message') or
                source.get('msg') or
                '无消息内容'
            )

            # 截取消息长度
            if len(message) > 800:
                message = message[:800] + "\n... (已截断)"

            # 提取其他有用字段
            extra_info = []
            for field in ['level', 'severity', 'service', 'pod_name', 'namespace', 'container_name']:
                if field in source:
                    extra_info.append(f"{field}={source[field]}")

            results.append(f"\n📋 [{i}/{len(hits)}] {timestamp}")
            if extra_info:
                results.append(f"   ℹ️  {' | '.join(extra_info)}")
            results.append(f"   📝 {message}")
            results.append("-" * 80)

        return "\n".join(results)

    except ValueError as e:
        return f"❌ 配置错误: {str(e)}"
    except Exception as e:
        logger.error(f"搜索日志时出错: {e}", exc_info=True)
        return f"❌ 搜索日志时出错: {str(e)}"


@mcp.tool()
def search_aws_logs_by_time(
    query: str,
    time_from: str,
    time_to: str = "now",
    index_pattern: str = "*bts-bigaccount*",
    size: int = 20,
    env: str = "alpha"
) -> str:
    """
    在 OpenSearch 中按指定时间范围搜索日志

    参数:
        query: 搜索关键词
        time_from: 开始时间（如 "2026-04-24T10:00:00", "now-2h", "now-1d"）
        time_to: 结束时间，默认 "now"
        index_pattern: 索引模式
        size: 返回结果数量
        env: 环境选择: "crm" CRM系统（密码认证）, "alpha" BTS Alpha测试环境（默认，SigV4认证）, "uat" BTS UAT测试环境, "prod" BTS线上环境

    返回:
        格式化的日志搜索结果

    示例:
        - search_aws_logs_by_time("ERROR", "now-12h", "now-6h")
        - search_aws_logs_by_time("exception", "2026-04-24T00:00:00", "2026-04-24T12:00:00", env="prod")
        - search_aws_logs_by_time("timeout", "now-3h", env="crm")
    """
    try:
        client, err = _acquire_client(env)
        if err:
            return err

        # 执行搜索
        result = _do_search(
            env, client,
            query=query,
            index_pattern=index_pattern,
            size=size,
            time_from=time_from,
            time_to=time_to
        )
        if result is None:
            return _fmt_failure(env, index_pattern, time_desc=f"（时间范围: {time_from} 到 {time_to}）")

        # 使用相同的提取逻辑
        hits, total_value = _extract_hits(result)

        if not hits:
            return f"未找到匹配的日志（时间范围: {time_from} 到 {time_to}）"

        results = [f"✅ 找到 {total_value} 条匹配日志（{time_from} 到 {time_to}），显示前 {len(hits)} 条：\n"]
        results.append("=" * 80)

        for i, hit in enumerate(hits, 1):
            source = hit.get('_source', {})
            timestamp = source.get('@timestamp', '未知时间')
            message = source.get('log', source.get('Message', source.get('message', '无消息内容')))

            if len(message) > 10000:
                message = message[:10000] + "\n... (已截断)"

            results.append(f"\n📋 [{i}/{len(hits)}] {timestamp}")
            results.append(f"   📝 {message}")
            results.append("-" * 80)

        return "\n".join(results)

    except Exception as e:
        logger.error(f"搜索日志时出错: {e}", exc_info=True)
        return f"❌ 搜索日志时出错: {str(e)}"


if __name__ == "__main__":
    logger.info("正在启动 MCP OpenSearch 日志服务器（多系统支持）...")
    for env_key, env_val in ENV_CONFIG.items():
        auth_info = env_val.get("auth_type", "cookie")
        logger.info(f"  [{env_key}] {env_val['name']}: {env_val['base_url']} (认证: {auth_info})")
    logger.info("提供工具:")
    logger.info("  - search_aws_logs: 搜索日志（按小时范围）")
    logger.info("  - search_aws_logs_by_time: 搜索日志（自定义时间范围）")
    logger.info("支持环境: crm(密码认证), alpha/uat/prod(SigV4认证)")
    logger.info("使用 Ctrl+C 停止服务器\n")

    mcp.run(transport='stdio')