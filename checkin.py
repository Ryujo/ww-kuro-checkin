#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
《鸣潮》库街区每日自动签到程序
功能：
1. 自动获取账号信息与绑定的《鸣潮》角色（无需手动查找角色 ID / 服务器 ID）
2. 《鸣潮》游戏每日签到（领取游戏内道具奖励）
3. 库街区社区每日签到 + 社区日常任务（浏览、点赞、分享，领满库洛币）
4. 支持多账号、GitHub Actions 摘要报告、可选消息推送
仅依赖 Python 标准库，无需安装第三方包。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# 确保控制台输出统一使用 UTF-8，避免中文乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

BEIJING_TZ = timezone(timedelta(hours=8))
API_BASE = "https://api.kurobbs.com"

ENDPOINTS = {
    "user_mine": f"{API_BASE}/user/mineV2",
    "user_sign_in": f"{API_BASE}/user/signIn",
    "role_list": f"{API_BASE}/user/role/findRoleList",
    "game_sign_init": f"{API_BASE}/encourage/signIn/initSignInV2",
    "game_sign_in": f"{API_BASE}/encourage/signIn/v2",
    "game_sign_record": f"{API_BASE}/encourage/signIn/queryRecordV2",
    "task_process": f"{API_BASE}/encourage/level/getTaskProcess",
    "task_share": f"{API_BASE}/encourage/level/shareTask",
    "gold_total": f"{API_BASE}/encourage/gold/getTotalGold",
    "forum_list": f"{API_BASE}/forum/list",
    "forum_post_detail": f"{API_BASE}/forum/getPostDetail",
    "forum_like": f"{API_BASE}/forum/like",
}

WUWA_GAME_ID = "3"
TOKEN_EXPIRED_CODES = {220, 401}
ALREADY_SIGNED_CODES = {1511, 1513}


class TokenExpiredError(RuntimeError):
    """登录凭证已失效或被其他设备顶掉。"""


class ApiError(RuntimeError):
    """接口请求或业务返回异常。"""


@dataclass
class AccountConfig:
    token: str
    name: str = ""
    dev_code: str = ""
    distinct_id: str = ""
    user_id: str = ""
    role_id: str = ""
    server_id: str = ""
    enable_game_signin: bool = True
    enable_bbs_tasks: bool = True

    def __post_init__(self) -> None:
        self.token = self.token.strip()
        # 如果未提供设备标识，基于 token 生成稳定的伪设备标识，避免每次运行都变化
        if not self.dev_code:
            digest = hashlib.sha256(f"kuro-dev:{self.token}".encode("utf-8")).hexdigest()
            self.dev_code = digest[:32].upper()
        if not self.distinct_id:
            self.distinct_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"kuro-dist:{self.token}"))


@dataclass
class AccountReport:
    account_label: str
    success: bool = True
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def add(self, text: str) -> None:
        self.lines.append(text)
        print(f"  {text}")

    def fail(self, text: str) -> None:
        self.success = False
        self.errors.append(text)
        self.lines.append(f"❌ {text}")
        print(f"  ❌ {text}")


class KuroClient:
    """库街区请求客户端（仅使用 Python 标准库）。"""

    def __init__(self, account: AccountConfig, timeout: int = 20) -> None:
        self.account = account
        self.timeout = timeout

    def _bbs_headers(self) -> dict[str, str]:
        return {
            "Host": "api.kurobbs.com",
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh-Hans;q=0.9",
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
            "source": "ios",
            "lang": "zh-Hans",
            "User-Agent": "KuroGameBox/48 CFNetwork/1492.0.1 Darwin/23.3.0",
            "channelId": "1",
            "channel": "appstore",
            "version": "2.2.0",
            "model": "iPhone15,2",
            "osVersion": "17.3",
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            "Cookie": f"user_token={self.account.token}",
            "distinct_id": self.account.distinct_id,
            "devCode": self.account.dev_code,
            "token": self.account.token,
        }

    def _game_headers(self) -> dict[str, str]:
        ua = (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_3 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) KuroGameBox/2.2.0"
        )
        return {
            "Host": "api.kurobbs.com",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh-Hans;q=0.9",
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
            "source": "ios",
            "Origin": "https://web-static.kurobbs.com",
            "Referer": "https://web-static.kurobbs.com/",
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "cors",
            "User-Agent": ua,
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            "devCode": f"127.0.0.1, {ua}",
            "token": self.account.token,
        }

    def post(
        self,
        url: str,
        data: dict[str, Any] | None = None,
        *,
        use_game_headers: bool = False,
        retries: int = 3,
    ) -> dict[str, Any]:
        encoded = urllib.parse.urlencode(data or {}).encode("utf-8")
        headers = self._game_headers() if use_game_headers else self._bbs_headers()

        last_err: Exception | None = None
        for attempt in range(1, retries + 1):
            req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                        raw = gzip.decompress(raw)
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ApiError(f"返回内容格式异常: {payload!r}")
                    code = payload.get("code")
                    if code in TOKEN_EXPIRED_CODES:
                        msg = payload.get("msg") or "登录已过期"
                        raise TokenExpiredError(
                            f"登录凭证已失效（{msg}）。库街区仅支持单端在线，如最近在手机或网页重新登录过，请更新凭证。"
                        )
                    return payload
            except TokenExpiredError:
                raise
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(attempt * 1.5)
                    continue
                raise ApiError(f"网络请求失败（{url}）：{exc}") from exc

        raise ApiError(f"网络请求失败（{url}）：{last_err}")

    def get_user_info(self) -> tuple[str, str]:
        resp = self.post(ENDPOINTS["user_mine"])
        if resp.get("code") != 200:
            raise ApiError(f"获取账号信息失败：{resp.get('msg') or resp}")
        data = resp.get("data") or {}
        mine = data.get("mine") if isinstance(data.get("mine"), dict) else data
        user_id = str(mine.get("userId") or self.account.user_id or "")
        user_name = str(mine.get("userName") or self.account.name or "库街区用户")
        if not user_id:
            raise ApiError("未能解析到库街区账号 ID，请确认登录凭证是否完整。")
        return user_id, user_name

    def get_wuwa_roles(self) -> list[dict[str, str]]:
        resp = self.post(ENDPOINTS["role_list"], {"gameId": WUWA_GAME_ID})
        if resp.get("code") != 200:
            raise ApiError(f"获取《鸣潮》角色列表失败：{resp.get('msg') or resp}")
        raw_roles = resp.get("data") or []
        if not isinstance(raw_roles, list):
            return []
        roles: list[dict[str, str]] = []
        for item in raw_roles:
            if not isinstance(item, dict):
                continue
            role_id = str(item.get("roleId") or "")
            server_id = str(item.get("serverId") or "")
            if role_id and server_id:
                roles.append(
                    {
                        "roleId": role_id,
                        "serverId": server_id,
                        "roleName": str(item.get("roleName") or role_id),
                        "serverName": str(item.get("serverName") or ""),
                    }
                )
        return roles

    def game_signin(self, user_id: str, role_id: str, server_id: str) -> tuple[bool, str]:
        now_bj = datetime.now(BEIJING_TZ)
        req_month = now_bj.strftime("%m")

        # 预加载签到状态（与官方页面流程一致，失败不阻断正式签到）
        try:
            self.post(
                ENDPOINTS["game_sign_init"],
                {
                    "gameId": WUWA_GAME_ID,
                    "serverId": server_id,
                    "roleId": role_id,
                    "userId": user_id,
                },
                use_game_headers=True,
                retries=1,
            )
        except ApiError:
            pass

        resp = self.post(
            ENDPOINTS["game_sign_in"],
            {
                "gameId": WUWA_GAME_ID,
                "serverId": server_id,
                "roleId": role_id,
                "userId": user_id,
                "reqMonth": req_month,
            },
            use_game_headers=True,
        )
        code = resp.get("code")
        msg = str(resp.get("msg") or "")

        if code == 200:
            reward_text = self._fetch_latest_reward(user_id, role_id, server_id)
            if reward_text:
                return True, f"签到成功，获得：{reward_text}"
            return True, "签到成功"

        if code in ALREADY_SIGNED_CODES or "已签到" in msg or "重复" in msg:
            reward_text = self._fetch_latest_reward(user_id, role_id, server_id)
            if reward_text:
                return True, f"今日已签到（今日奖励：{reward_text}）"
            return True, "今日已签到"

        return False, f"签到失败（状态码 {code}：{msg or '未知错误'}）"

    def _fetch_latest_reward(self, user_id: str, role_id: str, server_id: str) -> str:
        try:
            resp = self.post(
                ENDPOINTS["game_sign_record"],
                {
                    "gameId": WUWA_GAME_ID,
                    "serverId": server_id,
                    "roleId": role_id,
                    "userId": user_id,
                },
                use_game_headers=True,
                retries=1,
            )
            if resp.get("code") != 200:
                return ""
            records = resp.get("data") or []
            if isinstance(records, list) and records:
                latest = records[0]
                if isinstance(latest, dict):
                    goods_name = latest.get("goodsName") or ""
                    goods_num = latest.get("goodsNum") or ""
                    if goods_name:
                        return f"{goods_name} x{goods_num}" if goods_num else str(goods_name)
        except ApiError:
            return ""
        return ""

    def bbs_signin(self) -> tuple[bool, str]:
        resp = self.post(ENDPOINTS["user_sign_in"], {"gameId": "2"})
        code = resp.get("code")
        msg = str(resp.get("msg") or "")
        if code == 200:
            return True, "社区签到成功"
        if code in ALREADY_SIGNED_CODES or "已签到" in msg or "重复" in msg:
            return True, "社区今日已签到"
        return False, f"社区签到失败（状态码 {code}：{msg or '未知错误'}）"

    def get_task_process(self, user_id: str) -> list[dict[str, Any]]:
        resp = self.post(ENDPOINTS["task_process"], {"gameId": "0", "userId": user_id})
        if resp.get("code") != 200:
            raise ApiError(f"查询日常任务进度失败：{resp.get('msg') or resp}")
        data = resp.get("data") or {}
        tasks = data.get("dailyTask") or []
        return tasks if isinstance(tasks, list) else []

    def get_forum_posts(self) -> list[dict[str, Any]]:
        resp = self.post(
            ENDPOINTS["forum_list"],
            {
                "forumId": "9",
                "gameId": WUWA_GAME_ID,
                "pageIndex": "1",
                "pageSize": "20",
                "searchType": "3",
                "timeType": "0",
            },
        )
        if resp.get("code") != 200:
            raise ApiError(f"获取社区帖子列表失败：{resp.get('msg') or resp}")
        data = resp.get("data") or {}
        posts = data.get("postList") or []
        return posts if isinstance(posts, list) else []

    def view_post(self, post_id: str) -> bool:
        resp = self.post(
            ENDPOINTS["forum_post_detail"],
            {
                "isOnlyPublisher": "0",
                "postId": str(post_id),
                "showOrderTyper": "2",
            },
        )
        return resp.get("code") == 200

    def like_post(self, post: dict[str, Any]) -> bool:
        post_id = str(post.get("postId") or "")
        to_user_id = str(post.get("userId") or "")
        forum_id = str(post.get("gameForumId") or post.get("forumId") or "9")
        game_id = str(post.get("gameId") or WUWA_GAME_ID)
        if not post_id or not to_user_id:
            return False
        resp = self.post(
            ENDPOINTS["forum_like"],
            {
                "forumId": forum_id,
                "gameId": game_id,
                "likeType": "1",
                "operateType": "1",
                "postCommentId": "0",
                "postCommentReplyId": "0",
                "postId": post_id,
                "postType": "1",
                "toUserId": to_user_id,
            },
        )
        return resp.get("code") == 200

    def share_task(self) -> bool:
        resp = self.post(ENDPOINTS["task_share"], {"gameId": WUWA_GAME_ID})
        return resp.get("code") == 200

    def get_total_gold(self) -> int | None:
        try:
            resp = self.post(ENDPOINTS["gold_total"])
            if resp.get("code") == 200:
                data = resp.get("data") or {}
                gold = data.get("goldNum")
                if gold is not None:
                    return int(gold)
        except (ApiError, ValueError, TypeError):
            return None
        return None


def _gentle_pause() -> None:
    time.sleep(random.uniform(1.0, 2.2))


def run_for_account(account: AccountConfig, index: int) -> AccountReport:
    label = account.name or f"账号 {index}"
    print(f"\n========== 开始处理：{label} ==========")
    report = AccountReport(account_label=label)
    client = KuroClient(account)

    try:
        user_id, user_name = client.get_user_info()
    except TokenExpiredError as exc:
        report.fail(str(exc))
        return report
    except ApiError as exc:
        report.fail(str(exc))
        return report

    report.account_label = account.name or user_name
    report.add(f"👤 账号：{user_name}")

    # 1. 《鸣潮》游戏每日签到
    if account.enable_game_signin:
        roles: list[dict[str, str]] = []
        if account.role_id and account.server_id:
            roles = [
                {
                    "roleId": account.role_id,
                    "serverId": account.server_id,
                    "roleName": account.role_id,
                    "serverName": "",
                }
            ]
        else:
            try:
                roles = client.get_wuwa_roles()
            except (TokenExpiredError, ApiError) as exc:
                report.fail(str(exc))
                return report

        if not roles:
            report.fail("未在库街区查到已绑定的《鸣潮》角色，请先在库街区绑定游戏角色。")
        else:
            for role in roles:
                role_label = role["roleName"]
                if role["serverName"]:
                    role_label = f"{role_label}（{role['serverName']}）"
                try:
                    ok, detail = client.game_signin(user_id, role["roleId"], role["serverId"])
                    if ok:
                        report.add(f"🎮 《鸣潮》[{role_label}]：{detail}")
                    else:
                        report.fail(f"《鸣潮》[{role_label}]：{detail}")
                except (TokenExpiredError, ApiError) as exc:
                    report.fail(f"《鸣潮》[{role_label}]：{exc}")
                _gentle_pause()

    # 2. 库街区社区签到 + 日常任务
    if account.enable_bbs_tasks:
        try:
            ok, detail = client.bbs_signin()
            if ok:
                report.add(f"📌 {detail}")
            else:
                report.fail(detail)
            _gentle_pause()

            tasks = client.get_task_process(user_id)
            need_view = 0
            need_like = 0
            need_share = 0

            for task in tasks:
                remark = str(task.get("remark") or "")
                done = int(task.get("completeTimes") or 0)
                target = int(task.get("needActionTimes") or 0)
                remaining = max(0, target - done)
                if remaining == 0:
                    continue
                if "浏览" in remark:
                    need_view = max(need_view, remaining)
                elif "点赞" in remark:
                    need_like = max(need_like, remaining)
                elif "分享" in remark:
                    need_share = max(need_share, remaining)

            if need_view > 0 or need_like > 0:
                posts = client.get_forum_posts()
                if not posts:
                    report.add("⚠️ 未获取到社区帖子，跳过浏览与点赞任务")
                else:
                    if need_view > 0:
                        viewed = 0
                        for post in posts[:need_view]:
                            post_id = str(post.get("postId") or "")
                            if post_id and client.view_post(post_id):
                                viewed += 1
                            _gentle_pause()
                        report.add(f"📖 浏览帖子：完成 {viewed}/{need_view} 次")

                    if need_like > 0:
                        liked = 0
                        for post in posts[:need_like]:
                            if client.like_post(post):
                                liked += 1
                            _gentle_pause()
                        report.add(f"👍 点赞帖子：完成 {liked}/{need_like} 次")
            else:
                report.add("📖 浏览 / 点赞任务：今日已完成")

            if need_share > 0:
                shared = 0
                for _ in range(need_share):
                    if client.share_task():
                        shared += 1
                    _gentle_pause()
                report.add(f"🔗 分享帖子：完成 {shared}/{need_share} 次")
            else:
                report.add("🔗 分享任务：今日已完成")

            # 查询最终任务进度与库洛币余额
            final_tasks = client.get_task_process(user_id)
            completed_count = sum(
                1
                for t in final_tasks
                if int(t.get("completeTimes") or 0) >= int(t.get("needActionTimes") or 1)
            )
            if final_tasks:
                report.add(f"📋 社区日常进度：{completed_count}/{len(final_tasks)} 项已完成")

            gold = client.get_total_gold()
            if gold is not None:
                report.add(f"🪙 当前库洛币余额：{gold}")

        except TokenExpiredError as exc:
            report.fail(str(exc))
        except ApiError as exc:
            report.fail(f"社区日常任务执行异常：{exc}")

    return report


def load_accounts() -> list[AccountConfig]:
    accounts: list[AccountConfig] = []

    # 方式 1：环境变量 KURO_ACCOUNTS（支持多账号 JSON 数组）
    raw_accounts = os.environ.get("KURO_ACCOUNTS", "").strip()
    if raw_accounts:
        try:
            parsed = json.loads(raw_accounts)
        except json.JSONDecodeError as exc:
            raise ValueError(f"环境变量 KURO_ACCOUNTS 不是有效的 JSON 格式：{exc}") from exc
        if not isinstance(parsed, list):
            raise ValueError("环境变量 KURO_ACCOUNTS 必须是 JSON 数组。")
        for item in parsed:
            if isinstance(item, dict) and str(item.get("token") or "").strip():
                accounts.append(
                    AccountConfig(
                        token=str(item["token"]),
                        name=str(item.get("name") or ""),
                        dev_code=str(item.get("dev_code") or item.get("devCode") or ""),
                        distinct_id=str(item.get("distinct_id") or ""),
                        user_id=str(item.get("user_id") or item.get("userId") or ""),
                        role_id=str(item.get("role_id") or item.get("roleId") or ""),
                        server_id=str(item.get("server_id") or item.get("serverId") or ""),
                        enable_game_signin=bool(item.get("enable_game_signin", True)),
                        enable_bbs_tasks=bool(item.get("enable_bbs_tasks", True)),
                    )
                )

    # 方式 2：环境变量 KURO_TOKEN（单账号最简配置）
    single_token = os.environ.get("KURO_TOKEN", "").strip()
    if single_token and not accounts:
        accounts.append(
            AccountConfig(
                token=single_token,
                name=os.environ.get("KURO_NAME", "").strip(),
                dev_code=os.environ.get("KURO_DEV_CODE", "").strip(),
                distinct_id=os.environ.get("KURO_DISTINCT_ID", "").strip(),
                user_id=os.environ.get("KURO_USER_ID", "").strip(),
                role_id=os.environ.get("KURO_ROLE_ID", "").strip(),
                server_id=os.environ.get("KURO_SERVER_ID", "").strip(),
            )
        )

    # 方式 3：本地 config.json（用于本机测试）
    config_path = Path(__file__).resolve().parent / "config.json"
    if not accounts and config_path.exists():
        data = json.loads(config_path.read_text(encoding="utf-8"))
        items = data.get("accounts", []) if isinstance(data, dict) else data
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and str(item.get("token") or "").strip():
                    accounts.append(
                        AccountConfig(
                            token=str(item["token"]),
                            name=str(item.get("name") or ""),
                            dev_code=str(item.get("dev_code") or item.get("devCode") or ""),
                            distinct_id=str(item.get("distinct_id") or ""),
                            user_id=str(item.get("user_id") or item.get("userId") or ""),
                            role_id=str(item.get("role_id") or item.get("roleId") or ""),
                            server_id=str(item.get("server_id") or item.get("serverId") or ""),
                            enable_game_signin=bool(item.get("enable_game_signin", True)),
                            enable_bbs_tasks=bool(item.get("enable_bbs_tasks", True)),
                        )
                    )

    return accounts


def send_optional_notifications(title: str, content: str) -> None:
    """按需发送消息通知（仅当用户配置了对应环境变量时才会发送）。"""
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
                print("📨 已通过 Bark 发送签到通知")
        except Exception as exc:
            print(f"⚠️ Bark 通知发送失败：{exc}")

    # 2. Server酱（微信推送）
    sc_key = os.environ.get("SERVERCHAN_KEY", "").strip()
    if sc_key:
        try:
            url = f"https://sctapi.ftqq.com/{sc_key}.send"
            body = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
            req = urllib.request.Request(url, data=body, method="POST")
            with urllib.request.urlopen(req, timeout=15):
                print("📨 已通过 Server酱 发送签到通知")
        except Exception as exc:
            print(f"⚠️ Server酱 通知发送失败：{exc}")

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
                print("📨 已通过 PushPlus 发送签到通知")
        except Exception as exc:
            print(f"⚠️ PushPlus 通知发送失败：{exc}")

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
                print("📨 已通过 Webhook 发送签到通知")
        except Exception as exc:
            print(f"⚠️ Webhook 通知发送失败：{exc}")


def write_github_summary(title: str, reports: list[AccountReport]) -> None:
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_file:
        return
    parts = [f"## {title}\n"]
    for rep in reports:
        status_icon = "✅" if rep.success else "❌"
        parts.append(f"### {status_icon} {rep.account_label}\n")
        for line in rep.lines:
            parts.append(f"- {line}")
        parts.append("")
    Path(summary_file).write_text("\n".join(parts) + "\n", encoding="utf-8")


def main() -> int:
    now_str = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"《鸣潮》库街区自动签到启动（北京时间 {now_str}）")

    try:
        accounts = load_accounts()
    except Exception as exc:
        print(f"❌ 读取账号配置失败：{exc}")
        return 1

    if not accounts:
        print(
            "❌ 未检测到登录凭证！\n"
            "请在云端密钥中配置 KURO_TOKEN（或在本地创建 config.json 后再运行）。"
        )
        return 1

    reports = [run_for_account(acc, idx) for idx, acc in enumerate(accounts, start=1)]

    all_ok = all(rep.success for rep in reports)
    title = (
        f"鸣潮库街区自动签到完成（{datetime.now(BEIJING_TZ).strftime('%m-%d')}）"
        if all_ok
        else f"鸣潮库街区自动签到异常（{datetime.now(BEIJING_TZ).strftime('%m-%d')}）"
    )
    summary_text = "\n\n".join(
        f"【{rep.account_label}】\n" + "\n".join(rep.lines) for rep in reports
    )

    write_github_summary(title, reports)
    send_optional_notifications(title, summary_text)

    print("\n========== 执行汇总 ==========")
    print(summary_text)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
