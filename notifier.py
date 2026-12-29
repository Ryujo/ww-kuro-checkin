#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一消息推送模块（仅依赖 Python 标准库）。
支持：Bark（iOS）、Server酱（微信）、PushPlus（微信）、飞书/钉钉/企业微信 Webhook。
仅当配置了对应环境变量时才会发送。
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from typing import Any


def has_notification_channel() -> bool:
    """检查是否至少配置了一种消息推送渠道。"""
    return any(
        os.environ.get(key, "").strip()
        for key in ("BARK_URL", "SERVERCHAN_KEY", "PUSHPLUS_TOKEN", "WEBHOOK_URL")
    )


def send_optional_notifications(title: str, content: str, *, scene: str = "通知") -> list[str]:
    """按需发送消息通知，返回发送成功的渠道名称列表。"""
    sent_channels: list[str] = []

    # 1. Bark（iOS 常用推送）
    bark_url = os.environ.get("BARK_URL", "").strip().rstrip("/")
    if bark_url:
        try:
            body = json.dumps({"title": title, "body": content}).encode("utf-8")
            req = urllib.request.Request(
                bark_url,
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15):
                print(f"📨 已通过 Bark 发送{scene}")
                sent_channels.append("Bark")
        except Exception as exc:
            print(f"⚠️ Bark {scene}发送失败：{exc}")

    # 2. Server酱（微信推送）
    sc_key = os.environ.get("SERVERCHAN_KEY", "").strip()
    if sc_key:
        try:
            url = f"https://sctapi.ftqq.com/{sc_key}.send"
            body = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
            req = urllib.request.Request(url, data=body, method="POST")
            with urllib.request.urlopen(req, timeout=15):
                print(f"📨 已通过 Server酱 发送{scene}")
                sent_channels.append("Server酱")
        except Exception as exc:
            print(f"⚠️ Server酱 {scene}发送失败：{exc}")

    # 3. PushPlus（微信推送）
    pp_token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if pp_token:
        try:
            body = json.dumps(
                {
                    "token": pp_token,
                    "title": title,
                    "content": content.replace("\n", "<br>"),
                    "template": "html",
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                "https://www.pushplus.plus/send",
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15):
                print(f"📨 已通过 PushPlus 发送{scene}")
                sent_channels.append("PushPlus")
        except Exception as exc:
            print(f"⚠️ PushPlus {scene}发送失败：{exc}")

    # 4. 通用 Webhook（飞书 / 钉钉 / 企业微信文本机器人）
    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
    if webhook_url:
        try:
            text_body = f"{title}\n\n{content}"
            if "feishu.cn" in webhook_url or "larksuite.com" in webhook_url:
                payload: dict[str, Any] = {"msg_type": "text", "content": {"text": text_body}}
            else:
                payload = {"msgtype": "text", "text": {"content": text_body}}
            req = urllib.request.Request(
                webhook_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15):
                print(f"📨 已通过 Webhook 发送{scene}")
                sent_channels.append("Webhook")
        except Exception as exc:
            print(f"⚠️ Webhook {scene}发送失败：{exc}")

    return sent_channels
