#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
解密 rootai 项目中 ENC(v1:...) 密文的 secret-access-key，并写入本项目的 .env。

用法：
    # 主密钥来自环境变量 ROOTAI_DATA_KEY
    ROOTAI_DATA_KEY=<base64key> python3 decrypt_sk.py

    # 或从 macOS 钥匙串读取（服务名 "RootAI ROOTAI_DATA_KEY"）
    python3 decrypt_sk.py

密文格式与 rootai rootai-core SecretCipher 完全一致：
    ENC(v1:<Base64(iv(12B) || ciphertext+tag)>)，AES-256-GCM。

对应关系（rootai application-*.yml -> .env）：
    alpha.opensearch.secret-access-key      -> AWS_OPENSEARCH_ALPHA_SK
    uat  .opensearch-uat.secret-access-key  -> AWS_OPENSEARCH_UAT_SK
    prod .opensearch.secret-access-key      -> AWS_OPENSEARCH_PROD_SK
"""

import base64
import os
import subprocess
import sys
from pathlib import Path

# 密文取自 rootai 的 application-*.yml（alpha/uat 在 dev 和 alpha profile 一致，prod 在 prod profile）
CIPHERTEXT = {
    "AWS_OPENSEARCH_ALPHA_SK": "ENC(v1:5iPue3eJ0hjRMqRsynyho5jRRusf7m+rt8UrGMVNGXV+aMrT/IWRec+op5peF293yCRReoFoZdZdUcrx0irQ+lAdOro=)",
    "AWS_OPENSEARCH_UAT_SK": "ENC(v1:bsm2CQdF8erxqtyZaldB8vIkeYq2FVYQNxB1idxjMTSwyVGuKeteE6MQ0a2EMn+kbvIU+V68u/klAnMM+CflWQ7Ezt8=)",
    "AWS_OPENSEARCH_PROD_SK": "ENC(v1:z4qHZUnAVWVMHLzzMUTk1CEa5M7ZXR6RBBmHkioD3zyxhwL+lSTQMLmUp1iogij/cu7hv4AcHkZSeZAojl5PGg77d9g=)",
}

PREFIX = "ENC(v1:"
SUFFIX = ")"
IV_LEN = 12
TAG_BITS = 128
KEYCHAIN_SERVICE = "RootAI ROOTAI_DATA_KEY"

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def resolve_master_key() -> bytes:
    """按 rootai DataKeyResolver 的顺序取主密钥：环境变量 -> macOS 钥匙串。"""
    v = os.environ.get("ROOTAI_DATA_KEY", "").strip()
    if v:
        print("[+] 主密钥来源: 环境变量 ROOTAI_DATA_KEY")
        raw = base64.b64decode(v)
    else:
        try:
            out = subprocess.run(
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                capture_output=True, text=True, timeout=10,
            )
            if out.returncode != 0:
                raise RuntimeError("钥匙串中未找到「%s」" % KEYCHAIN_SERVICE)
            v = out.stdout.strip()
            print("[+] 主密钥来源: macOS 钥匙串（%s）" % KEYCHAIN_SERVICE)
            raw = base64.b64decode(v)
        except FileNotFoundError:
            raise RuntimeError("非 macOS 且未设置 ROOTAI_DATA_KEY，无法取得主密钥")
    if len(raw) != 32:
        raise ValueError("主密钥解码后应为 32 字节，实际 %d" % len(raw))
    return raw


def decrypt(key: bytes, enc_text: str) -> str:
    """AES-256-GCM 解密，与 rootai SecretCipher.decrypt 一致。"""
    if not (enc_text.startswith(PREFIX) and enc_text.endswith(SUFFIX)):
        raise ValueError("非 ENC(v1:...) 密文格式")
    blob = base64.b64decode(enc_text[len(PREFIX):-len(SUFFIX)])
    iv, ct = blob[:IV_LEN], blob[IV_LEN:]

    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM(key).decrypt(iv, ct, None).decode("utf-8")
    except ImportError:
        # 回退到 pycryptodome
        from Crypto.Cipher import AES
        cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
        return cipher.decrypt(ct).decode("utf-8")


def update_env(secrets: dict) -> None:
    """把解密结果写进 .env（保留原文件其它内容，只更新对应 key）。"""
    if not ENV_FILE.exists():
        raise FileNotFoundError(".env 不存在: %s" % ENV_FILE)

    lines = ENV_FILE.read_text().splitlines()
    found = set()
    for i, line in enumerate(lines):
        for key, val in secrets.items():
            if line.startswith(key + "="):
                lines[i] = "%s=%s" % (key, val)
                found.add(key)
    for key, val in secrets.items():
        if key not in found:
            lines.append("%s=%s" % (key, val))
    ENV_FILE.write_text("\n".join(lines) + "\n")
    print("[+] 已写入 .env: %s" % ", ".join(secrets.keys()))


def main():
    key = resolve_master_key()
    secrets = {}
    for env_key, ct in CIPHERTEXT.items():
        try:
            secrets[env_key] = decrypt(key, ct)
            print("[+] %s 解密成功（%d 字符）" % (env_key, len(secrets[env_key])))
        except Exception as e:
            print("[!] %s 解密失败: %s" % (env_key, e))
    if not secrets:
        print("[!] 无任一 SK 解密成功，请检查主密钥是否正确")
        sys.exit(1)
    update_env(secrets)
    print("完成。")


if __name__ == "__main__":
    main()