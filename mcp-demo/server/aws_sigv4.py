#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
AWS OpenSearch SigV4 客户端（固定 AK/SK + STS AssumeRole）

对齐 rootai 项目 prodOpenSearchClient(OpenSearchProperties) 的访问链路：
  本地 AK/SK → STS AssumeRole 拿临时凭证 → SigV4 签名直连 OpenSearch REST _search。

无需浏览器 SSO 登录、无需 cookies。临时凭证缓存，过期前 5 分钟自动续期。

依赖: pip install boto3 requests-aws4auth

Author: FlyAIBox
Date: 2026.12.15
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import requests

logger = logging.getLogger(__name__)

# SigV4 服务名固定 "es"（OpenSearch / Elasticsearch 在 AWS 都用这个）
_SERVICE = "es"

# 凭证过期前多久强制刷新（秒），对齐 rootai 的 REFRESH_BUFFER_SECONDS
_REFRESH_BUFFER_SECONDS = 300


class SigV4OpenSearchClient:
    """固定 AK/SK + STS AssumeRole + SigV4 直连 OpenSearch 客户端"""

    def __init__(
        self,
        endpoint: str,
        region: str,
        role_arn: str,
        access_key_id: str,
        secret_access_key: str,
        session_duration_seconds: int = 3600,
        request_timeout_seconds: int = 30,
    ):
        self.endpoint = endpoint.rstrip('/')
        self.region = region
        self.role_arn = role_arn
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.session_duration_seconds = session_duration_seconds
        self.request_timeout_seconds = request_timeout_seconds

        # 懒加载：临时凭证 + SigV4 认证对象
        self._sts = None
        self._auth = None
        self._expiry = None

    def _get_sts(self):
        """懒加载 STS 客户端（用本地 AK/SK 直连，不依赖 ~/.aws 凭证链）"""
        if self._sts is None:
            import boto3
            self._sts = boto3.client(
                "sts",
                region_name=self.region,
                aws_access_key_id=self.access_key_id,
                aws_secret_access_key=self.secret_access_key,
            )
        return self._sts

    def _get_auth(self):
        """拿（或刷新）SigV4 认证对象，过期前 5 分钟自动续期。"""
        now = datetime.now(timezone.utc)
        if self._auth is None or self._expiry is None \
                or (self._expiry - now).total_seconds() < _REFRESH_BUFFER_SECONDS:
            from requests_aws4auth import AWS4Auth

            resp = self._get_sts().assume_role(
                RoleArn=self.role_arn,
                RoleSessionName="mcp-opensearch-sigv4-session",
                DurationSeconds=self.session_duration_seconds,
            )
            c = resp["Credentials"]
            self._auth = AWS4Auth(
                c["AccessKeyId"],
                c["SecretAccessKey"],
                self.region,
                _SERVICE,
                session_token=c["SessionToken"],
            )
            self._expiry = c["Expiration"]
            logger.info("SigV4 凭证已刷新，有效期至 %s", self._expiry)
        return self._auth

    def is_ready(self) -> bool:
        return bool(
            self.endpoint and self.role_arn
            and self.access_key_id and self.secret_access_key
        )

    def search(
        self,
        query: str,
        index_pattern: str = "logs-*",
        size: int = 20,
        time_from: str = "now-1h",
        time_to: str = "now",
    ) -> Optional[Dict[str, Any]]:
        """
        直连 OpenSearch _search（Lucene query_string + @timestamp range）。

        返回标准 OpenSearch 响应（顶层 hits），与 Dashboards 代理返回的 rawResponse 结构不同。
        """
        body = {
            "query": {
                "bool": {
                    "must": [
                        {"query_string": {"query": query}},
                        {"range": {"@timestamp": {"gte": time_from, "lte": time_to}}},
                    ]
                }
            },
            "size": size,
            "sort": [{"@timestamp": {"order": "desc"}}],
        }
        return self._post(f"/{index_pattern}/_search", body)

    def _post(self, path: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        url = f"{self.endpoint}{path}"
        try:
            resp = requests.post(
                url,
                auth=self._get_auth(),
                headers={"Content-Type": "application/json"},
                data=json.dumps(body),
                timeout=self.request_timeout_seconds,
            )
            if resp.status_code != 200:
                logger.error("OpenSearch 请求失败: status=%s body=%s", resp.status_code, resp.text[:1000])
                return None
            return resp.json()
        except Exception as e:
            logger.exception("OpenSearch 请求异常: %s", e)
            return None