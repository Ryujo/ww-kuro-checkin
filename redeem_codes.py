#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
《鸣潮》库街区新兑换码自动监控与提醒程序
功能：
1. 自动巡查库街区《鸣潮》官方账号与社区最新兑换码帖（无需登录凭证，不顶号）
2. 采用“多作者交叉印证 + 官方优先”机制提取兑换码，过滤无关字符与噪声
3. 自动识别参考有效期、跳过已过期码，并通过本地记录文件去重避免重复打扰
4. 仅在发现新兑换码时推送手机通知，并在云端生成运行摘要
仅依赖 Python 标准库，无需安装第三方包。
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from notifier import has_notification_channel, send_optional_notifications

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

BEIJING_TZ = timezone(timedelta(hours=8))
API_BASE = "https://api.kurobbs.com"
POST_URL_PREFIX = "https://www.kurobbs.com/mc/post/"

WUWA_GAME_ID = "3"
OFFICIAL_USER_ID = "10012001"  # 库街区《鸣潮》官方账号

SEARCH_KEYWORDS = ("兑换码", "前瞻兑换码", "礼包码")
CODE_CONTEXT_KEYWORDS = ("兑换码", "礼包码", "cdk", "星声")

STATE_PATH = Path(__file__).resolve().parent / "data" / "redeem_codes.json"

# 常见非兑换码的大写英文词（如平台名、设备名、社区名等）
STOPWORDS = {
    "KUROBBS",
    "KUROGAMES",
    "WUTHERING",
    "WUTHERINGWAVES",
    "WAVES",
    "BILIBILI",
    "YOUTUBE",
    "TWITTER",
    "DISCORD",
    "WECHAT",
    "DOUYIN",
    "WEIBO",
    "TAPTAP",
    "IPHONE",
    "ANDROID",
    "WINDOWS",
    "MACBOOK",
    "DESKTOP",
    "PLAYSTATION",
    "STEAM",
    "CHROME",
    "SAFARI",
    "GITHUB",
    "GOOGLE",
    "APPLE",
    "VERSION",
    "OFFICIAL",
    "REDEEM",
    "DOWNLOAD",
    "SERVER",
    "GLOBAL",
    "UPDATE",
    "NOTICE",
    "DIRECTX",
    "NVIDIA",
    "GEFORCE",
    "TAPPO",
    "WUWATAPPO",
    "HTTPS",
    "CDKEY",
}

# 匹配独立出现的大写字母/数字组合（6~24 位）
CODE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_./:-])[A-Z0-9]{6,24}(?![A-Za-z0-9_./:-])")

# 匹配常见的有效期写法，如：
# 有效期至2026年12月13日23:59 / 有效期至2026.12.14 / 截止12月13日23:59 / 12.13 23:59失效
EXPIRY_PATTERNS = (
    re.compile(
        r"(?:有效期[至到]?|截止[至到]?|截至|过期时间[：:]?)\s*"
        r"(?:(?P<year>20\d{2})\s*[年./-]\s*)?"
        r"(?P<month>\d{1,2})\s*[月./-]\s*(?P<day>\d{1,2})\s*日?"
        r"(?:\s*(?P<hour>\d{1,2})[:：](?P<minute>\d{2}))?"
    ),
    re.compile(
        r"(?:(?P<year>20\d{2})\s*[年./-]\s*)?"
        r"(?P<month>\d{1,2})\s*[月./-]\s*(?P<day>\d{1,2})\s*日?"
        r"\s*(?P<hour>\d{1,2})[:：](?P<minute>\d{2})\s*(?:失效|过期|截止|结束)"
    ),
)


@dataclass
class PostItem:
    post_id: str
    user_id: str
    user_name: str
    is_official: bool
    created_at: datetime
    title: str
    summary: str
    full_text: str = ""

    @property
    def url(self) -> str:
        return f"{POST_URL_PREFIX}{self.post_id}"


@dataclass
class DiscoveredCode:
    code: str
    authors: set[str] = field(default_factory=set)
    official: bool = False
    first_seen_at: datetime | None = None
    latest_post_at: datetime | None = None
    source_title: str = ""
    source_url: str = ""
    expire_at: datetime | None = None
    expire_hint: str = ""


def _strip_markup(text: str) -> str:
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return text.replace("\xa0", " ")


def extract_candidate_codes(text: str) -> set[str]:
    """从帖子文本中提取符合《鸣潮》兑换码格式的大写候选码。"""
    cleaned = _strip_markup(text)
    found: set[str] = set()
    for token in CODE_TOKEN_RE.findall(cleaned):
        if token in STOPWORDS:
            continue
        # 至少包含 3 个英文字母，排除纯数字日期/UID 或诸如 2026V1 这类短版本号
        if sum(ch.isalpha() for ch in token) < 3:
            continue
        found.add(token)
    return found


def parse_expiry_from_text(text: str, reference_time: datetime) -> tuple[datetime | None, str]:
    """尝试从帖子内容中解析参考截止时间。"""
    cleaned = _strip_markup(text)
    for pattern in EXPIRY_PATTERNS:
        match = pattern.search(cleaned)
        if not match:
            continue
        try:
            month = int(match.group("month"))
            day = int(match.group("day"))
            hour = int(match.group("hour")) if match.group("hour") is not None else 23
            minute = int(match.group("minute")) if match.group("minute") is not None else 59
            if match.group("year") is not None:
                year = int(match.group("year"))
            else:
                year = reference_time.year
                # 跨年场景：12 月发布的帖子写着 1 月过期，年份加 1
                if reference_time.month == 12 and month == 1:
                    year += 1
                elif reference_time.month == 1 and month == 12:
                    year -= 1
            expire_dt = datetime(year, month, day, hour, minute, tzinfo=BEIJING_TZ)
            # 过滤明显不合理的解析结果（例如早于发帖时间 1 天以上或晚于发帖时间 1 年以上）
            if expire_dt < reference_time - timedelta(days=1):
                continue
            if expire_dt > reference_time + timedelta(days=366):
                continue
            return expire_dt, expire_dt.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return None, ""


def _kuro_post(path: str, data: dict[str, Any], retries: int = 3) -> dict[str, Any]:
    url = f"{API_BASE}{path}"
    headers = {
        "source": "ios",
        "devCode": "127.0.0.1",
        "version": "2.2.0",
        "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        "User-Agent": "KuroGameBox/48 CFNetwork/1492.0.1 Darwin/23.3.0",
    }
    encoded = urllib.parse.urlencode(data).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                payload = json.loads(raw.decode("utf-8"))
                if isinstance(payload, dict):
                    return payload
                raise RuntimeError(f"响应格式异常：{payload!r}")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(attempt * 1.2)
                continue
            raise RuntimeError(f"请求库街区失败（{path}）：{exc}") from exc
    raise RuntimeError(f"请求库街区失败（{path}）：{last_err}")


def _parse_timestamp_ms(raw_ts: Any) -> datetime | None:
    if raw_ts is None or str(raw_ts).strip() == "":
        return None
    try:
        val = int(raw_ts)
        if val > 10**12:
            val_sec = val / 1000.0
        else:
            val_sec = float(val)
        return datetime.fromtimestamp(val_sec, BEIJING_TZ)
    except (ValueError, TypeError, OSError):
        return None


def _parse_post_time_str(raw_str: Any) -> datetime | None:
    text = str(raw_str or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=BEIJING_TZ)
        except ValueError:
            continue
    return None


def fetch_candidate_posts(max_posts: int = 30) -> list[PostItem]:
    """收集库街区《鸣潮》近期与兑换码相关的帖子（社区最新 + 官方动态）。"""
    seen: dict[str, PostItem] = {}

    # 1. 按关键词搜索最新社区帖
    for kw in SEARCH_KEYWORDS:
        resp = _kuro_post(
            "/forum/search/v2/post",
            {
                "gameId": WUWA_GAME_ID,
                "keyword": kw,
                "pageIndex": "1",
                "pageSize": "20",
                "searchType": "1",
            },
        )
        if resp.get("code") != 200:
            print(f"⚠️ 搜索关键词“{kw}”返回异常：{resp.get('msg') or resp.get('code')}")
            continue
        post_list = (resp.get("data") or {}).get("postList") or []
        for raw in post_list:
            if not isinstance(raw, dict):
                continue
            post_id = str(raw.get("postId") or "").strip()
            if not post_id or post_id in seen:
                continue
            created = _parse_timestamp_ms(raw.get("createTimestamp"))
            if created is None:
                continue
            title = _strip_markup(str(raw.get("postTitle") or "")).strip()
            summary = str(raw.get("postContent") or "").strip()
            user_id = str(raw.get("userId") or "").strip()
            is_official = str(raw.get("isOfficial") or "0") == "1" or user_id == OFFICIAL_USER_ID
            seen[post_id] = PostItem(
                post_id=post_id,
                user_id=user_id,
                user_name=str(raw.get("userName") or ""),
                is_official=is_official,
                created_at=created,
                title=title,
                summary=summary,
            )

    # 2. 检查《鸣潮》官方账号最新动态中是否直接发布了兑换码
    try:
        official_resp = _kuro_post(
            "/forum/getMinePost",
            {
                "otherUserId": OFFICIAL_USER_ID,
                "pageIndex": "1",
                "pageSize": "20",
                "type": "1",
            },
            retries=2,
        )
        if official_resp.get("code") == 200:
            for raw in (official_resp.get("data") or {}).get("postList") or []:
                if not isinstance(raw, dict):
                    continue
                post_id = str(raw.get("postId") or "").strip()
                if not post_id or post_id in seen:
                    continue
                title = _strip_markup(str(raw.get("postTitle") or "")).strip()
                summary = str(raw.get("postContent") or "").strip()
                combined = f"{title} {summary}".lower()
                if not any(k in combined for k in ("兑换码", "礼包码", "前瞻", "特别通讯", "直播")):
                    continue
                created = _parse_timestamp_ms(raw.get("createTimestamp")) or datetime.now(BEIJING_TZ)
                seen[post_id] = PostItem(
                    post_id=post_id,
                    user_id=OFFICIAL_USER_ID,
                    user_name="鸣潮官方",
                    is_official=True,
                    created_at=created,
                    title=title,
                    summary=summary,
                )
    except RuntimeError as exc:
        print(f"⚠️ 拉取官方账号动态时出错（不影响社区搜索）：{exc}")

    # 按发布时间从新到旧排序，只取最近的 max_posts 篇拉取详情
    ordered = sorted(seen.values(), key=lambda p: p.created_at, reverse=True)
    return ordered[:max_posts]


def hydrate_post_details(posts: list[PostItem]) -> None:
    """拉取帖子完整正文，避免搜索摘要截断遗漏后半段兑换码。"""
    for post in posts:
        try:
            resp = _kuro_post(
                "/forum/getPostDetail",
                {
                    "isOnlyPublisher": "0",
                    "postId": post.post_id,
                    "showOrderTyper": "2",
                },
                retries=2,
            )
            texts = [post.title, post.summary]
            if resp.get("code") == 200:
                detail = (resp.get("data") or {}).get("postDetail") or {}
                post_time = _parse_post_time_str(detail.get("postTime"))
                if post_time is not None:
                    post.created_at = post_time
                for block in detail.get("postContent") or []:
                    if isinstance(block, dict) and block.get("contentType") == 1:
                        content = str(block.get("content") or "").strip()
                        if content:
                            texts.append(content)
            post.full_text = "\n".join(texts)
        except RuntimeError:
            post.full_text = f"{post.title}\n{post.summary}"
        time.sleep(0.15)


def aggregate_codes(
    posts: list[PostItem],
    *,
    now: datetime,
    lookback_days: int | None,
    min_authors: int = 2,
    skip_expired: bool = True,
) -> list[DiscoveredCode]:
    """根据多作者交叉印证与官方优先规则汇总可信兑换码。"""
    cutoff = now - timedelta(days=lookback_days) if lookback_days is not None else None
    code_map: dict[str, DiscoveredCode] = {}

    for post in posts:
        if cutoff is not None and post.created_at < cutoff:
            continue
        text = post.full_text or f"{post.title}\n{post.summary}"
        if not any(kw in text.lower() for kw in CODE_CONTEXT_KEYWORDS):
            continue
        candidates = extract_candidate_codes(text)
        if not candidates:
            continue

        expire_dt, expire_hint = parse_expiry_from_text(text, post.created_at)

        for code in candidates:
            item = code_map.get(code)
            if item is None:
                item = DiscoveredCode(code=code)
                code_map[code] = item
            if post.user_id:
                item.authors.add(post.user_id)
            if post.is_official:
                item.official = True
            if item.first_seen_at is None or post.created_at < item.first_seen_at:
                item.first_seen_at = post.created_at
            if item.latest_post_at is None or post.created_at > item.latest_post_at:
                item.latest_post_at = post.created_at
                item.source_title = post.title
                item.source_url = post.url
            # 优先保留明确解析出的有效期（若多篇帖子均提到，取较晚的那一条以免误判）
            if expire_dt is not None:
                if item.expire_at is None or expire_dt > item.expire_at:
                    item.expire_at = expire_dt
                    item.expire_hint = expire_hint

    # 1. 过滤掉未通过印证阈值的候选词
    verified = [
        item
        for item in code_map.values()
        if item.official or len(item.authors) >= min_authors
    ]

    # 2. 去除因标题截断产生的残缺前缀（如 NEWFED 是 NEWFEDERATION 的前缀且热度更低）
    filtered: list[DiscoveredCode] = []
    for item in verified:
        is_truncated_prefix = any(
            other.code != item.code
            and other.code.startswith(item.code)
            and len(other.authors) >= len(item.authors)
            for other in verified
        )
        if is_truncated_prefix:
            continue
        if skip_expired and item.expire_at is not None and item.expire_at < now:
            continue
        filtered.append(item)

    filtered.sort(
        key=lambda x: (
            not x.official,
            -len(x.authors),
            -(x.latest_post_at.timestamp() if x.latest_post_at else 0.0),
            x.code,
        )
    )
    return filtered


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    if not path.exists():
        return {"updated_at": "", "codes": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("codes"), dict):
            return data
    except (json.JSONDecodeError, OSError) as exc:
        print(f"⚠️ 读取历史记录文件失败，将重新初始化：{exc}")
    return {"updated_at": "", "codes": {}}


def save_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def format_notification(new_codes: list[DiscoveredCode]) -> tuple[str, str]:
    now_str = datetime.now(BEIJING_TZ).strftime("%m-%d")
    title = f"鸣潮发现 {len(new_codes)} 个新兑换码！（{now_str}）"

    lines: list[str] = ["发现新的《鸣潮》兑换码，复制即可到游戏内兑换：", ""]
    for item in new_codes:
        lines.append(item.code)
    lines.append("")

    # 补充参考有效期与来源贴信息
    expire_hints = sorted({item.expire_hint for item in new_codes if item.expire_hint})
    if expire_hints:
        lines.append(f"⏰ 参考有效期至：{' / '.join(expire_hints)}（以游戏内实际为准）")
    else:
        lines.append("⏰ 限时兑换码通常 1~3 天内过期，建议尽快领取")

    sample = new_codes[0]
    if sample.source_title:
        lines.append(f"📌 来源帖：{sample.source_title}")
    if sample.source_url:
        lines.append(f"🔗 查看原帖：{sample.source_url}")

    lines.append("")
    lines.append("🎮 兑换路径：进入游戏 → 终端 → 设置 → 其他设置 → 兑换码")
    return title, "\n".join(lines)


def write_github_summary(
    *,
    now_str: str,
    lookback_days: int,
    new_codes: list[DiscoveredCode],
    active_codes: list[DiscoveredCode],
    historical_codes: list[DiscoveredCode],
) -> None:
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_file:
        return
    parts = [f"## 鸣潮兑换码自动巡查报告（{now_str}）\n"]
    if new_codes:
        parts.append(f"### 🎉 发现 {len(new_codes)} 个新兑换码\n")
        for item in new_codes:
            expire_part = f"（参考有效期至 {item.expire_hint}）" if item.expire_hint else ""
            parts.append(f"- `{item.code}`{expire_part} — {len(item.authors)} 位社区用户印证")
        parts.append("")
    elif active_codes:
        parts.append(f"### ✅ 近 {lookback_days} 天内无新增兑换码（已有 {len(active_codes)} 个近期码已提醒过）\n")
        for item in active_codes:
            parts.append(f"- `{item.code}`")
        parts.append("")
    else:
        parts.append(f"### ℹ️ 近 {lookback_days} 天内暂无新发布的兑换码\n")
        if historical_codes:
            parts.append("最近一次在库街区检测到的历史兑换码（已过时效窗口，不触发推送）：\n")
            for item in historical_codes[:5]:
                dt_str = item.latest_post_at.strftime("%Y-%m-%d") if item.latest_post_at else ""
                parts.append(f"- `{item.code}`（{dt_str}，{len(item.authors)} 位用户提及）")
            parts.append("")
    Path(summary_file).write_text("\n".join(parts) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="《鸣潮》库街区新兑换码自动监控与提醒")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=int(os.environ.get("CODE_LOOKBACK_DAYS", "7")),
        help="只提醒最近多少天内发布的兑换码（默认 7 天）",
    )
    parser.add_argument(
        "--min-authors",
        type=int,
        default=int(os.environ.get("CODE_MIN_AUTHORS", "2")),
        help="至少多少位不同社区用户提及才视为有效兑换码（默认 2）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅预览检测结果，不写入记录文件，也不发送正式通知",
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="发送一条测试通知，验证手机推送是否畅通",
    )
    args = parser.parse_args()

    now = datetime.now(BEIJING_TZ)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    print(f"《鸣潮》新兑换码自动监控启动（北京时间 {now_str}）")

    if args.test_notify or os.environ.get("TEST_NOTIFY", "").strip().lower() in ("1", "true", "yes"):
        if not has_notification_channel():
            print("⚠️ 尚未配置任何手机推送渠道（BARK_URL / SERVERCHAN_KEY / PUSHPLUS_TOKEN / WEBHOOK_URL），无法发送测试通知。")
            return 1
        sent = send_optional_notifications(
            "鸣潮兑换码提醒测试",
            f"恭喜！你的手机推送已配置成功（北京时间 {now_str}）。\n以后一旦发现新的《鸣潮》兑换码，会第一时间发到这里。",
            scene="测试通知",
        )
        return 0 if sent else 1

    try:
        posts = fetch_candidate_posts(max_posts=30)
    except RuntimeError as exc:
        print(f"❌ 巡查库街区失败：{exc}")
        return 1

    print(f"🔍 已收集 {len(posts)} 篇候选帖子，正在读取正文并交叉核对...")
    hydrate_post_details(posts)

    active_codes = aggregate_codes(
        posts,
        now=now,
        lookback_days=args.lookback_days,
        min_authors=args.min_authors,
        skip_expired=True,
    )

    state = load_state()
    known_codes: dict[str, Any] = state.setdefault("codes", {})
    new_codes = [item for item in active_codes if item.code not in known_codes]

    historical_codes: list[DiscoveredCode] = []
    if not active_codes:
        historical_codes = aggregate_codes(
            posts,
            now=now,
            lookback_days=None,
            min_authors=args.min_authors,
            skip_expired=False,
        )

    if new_codes:
        print(f"\n🎉 发现 {len(new_codes)} 个新兑换码：")
        for item in new_codes:
            expire_info = f" | 参考有效期至：{item.expire_hint}" if item.expire_hint else ""
            post_dt = item.latest_post_at.strftime("%Y-%m-%d %H:%M") if item.latest_post_at else ""
            print(f"  - {item.code}（{len(item.authors)} 位用户印证，最新帖子 {post_dt}{expire_info}）")

        title, content = format_notification(new_codes)
        if args.dry_run:
            print("\n🧪 预览模式（dry-run），拟发送通知内容如下：")
            print(f"标题：{title}\n{content}")
        else:
            if has_notification_channel():
                send_optional_notifications(title, content, scene="兑换码提醒")
            else:
                print(
                    "ℹ️ 未配置手机推送密钥（BARK_URL / SERVERCHAN_KEY / PUSHPLUS_TOKEN / WEBHOOK_URL），"
                    "本次仅记录在运行摘要与 data/redeem_codes.json 中。"
                )

            for item in new_codes:
                known_codes[item.code] = {
                    "notified_at": now.strftime("%Y-%m-%d %H:%M"),
                    "post_time": item.latest_post_at.strftime("%Y-%m-%d %H:%M") if item.latest_post_at else "",
                    "expire_hint": item.expire_hint,
                    "authors_count": len(item.authors),
                    "source_title": item.source_title,
                    "source_url": item.source_url,
                }
            state["updated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            save_state(state)
            print(f"💾 已将新兑换码写入去重记录：{STATE_PATH.name}")
    elif active_codes:
        print(f"\n✅ 近 {args.lookback_days} 天内检测到的 {len(active_codes)} 个兑换码均已提醒过，无需重复推送：")
        for item in active_codes:
            print(f"  - {item.code}")
    else:
        print(f"\nℹ️ 近 {args.lookback_days} 天内暂未发现新发布的有效兑换码。")
        if historical_codes:
            print("📋 参考：库街区最近一次出现的历史兑换码（已过时效窗口，不会推送）：")
            for item in historical_codes[:5]:
                dt_str = item.latest_post_at.strftime("%Y-%m-%d") if item.latest_post_at else ""
                expire_info = f"，有效期至 {item.expire_hint}" if item.expire_hint else ""
                print(f"  - {item.code}（{dt_str}，{len(item.authors)} 位用户印证{expire_info}）")

    write_github_summary(
        now_str=now_str,
        lookback_days=args.lookback_days,
        new_codes=new_codes,
        active_codes=active_codes,
        historical_codes=historical_codes,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
