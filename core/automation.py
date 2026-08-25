"""Playwright 自动化：在抖音网页版私信页面给指定好友发送消息。

发送逻辑参考 douyin-cloud-streak（MIT），要点：
- 点击联系人后校验右侧会话确实切换（防止限流时错发给上一个人）；
- 列表点击失败时用搜索框兜底；
- 检测"操作频繁 / 安全验证"等提示，命中即停本轮；
- 发送前清空输入框，发送后校验输入框已清空。
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

import requests

from .browser import open_browser
from . import ledger, worker
from .config import DATA_DIR, load_config
from .guard import detect_rate_limit
from .msg_builder import build_message
from .runtime import load_runtime, update_runtime
from .sender import creator_channel

logger = logging.getLogger("douyin-cloud-streak")

STATE_PATH = DATA_DIR / "state.json"
SCREENSHOT_PATH = DATA_DIR / "last_error.png"
CHAT_URL = "https://www.douyin.com/chat"
LOGIN_TEXTS = ["扫码登录", "验证码登录", "登录后查看", "登录后即可"]


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _screenshot(page) -> None:
    try:
        page.screenshot(path=str(SCREENSHOT_PATH), timeout=5000)
        logger.info("已保存页面截图: %s", SCREENSHOT_PATH)
    except Exception:
        pass


# ── 登录检测 ──────────────────────────────────────────────────────────────


def check_login(page) -> tuple[bool, str]:
    """返回 (是否已登录, 说明)。宁可误报掉线，也不要带着过期登录态硬跑。"""
    url = page.url
    if "login" in url.lower() or "passport" in url.lower():
        return False, f"页面已跳转到登录页（{url}）"

    try:
        qr = page.locator("#animate_qrcode_container")
        if qr.count() and qr.first.is_visible():
            return False, "页面出现扫码登录二维码，登录态已过期"
    except Exception:
        pass

    for text in LOGIN_TEXTS:
        try:
            loc = page.get_by_text(text, exact=False)
            for i in range(min(loc.count(), 3)):
                if loc.nth(i).is_visible():
                    return False, f"页面出现登录提示「{text}」"
        except Exception:
            continue

    cookies = page.context.cookies()
    if not any(c["name"].startswith("sessionid") for c in cookies):
        return False, "未检测到 sessionid Cookie"
    return True, "ok"


# ── 联系人定位 ────────────────────────────────────────────────────────────


def _find_contact(page, name: str):
    """优先按全文精确匹配联系人标题，避免误点其他会话里的消息预览。"""
    exact = page.get_by_text(name, exact=True)
    if exact.count():
        return exact.first
    return page.locator(".conversationConversationItemtitle").filter(has_text=name).first


def _verify_in_conversation(page, name: str) -> bool:
    """右侧会话顶部标题区域（x>300 且 y<100）出现目标昵称才算切换成功。"""
    for exact in (True, False):
        try:
            loc = page.get_by_text(name, exact=exact)
            for i in range(loc.count()):
                try:
                    box = loc.nth(i).bounding_box()
                except Exception:
                    continue
                if box and box.get("x", 0) > 300 and box.get("y", 0) < 100:
                    return True
        except Exception:
            continue
    return False


def _search_and_open(page, name: str) -> bool:
    """搜索兜底：好友不在聊天列表时，用搜索框找到并打开会话。"""
    try:
        box = page.get_by_placeholder("搜索", exact=False).first
        if box.count() == 0:
            return False
        box.click()
        box.fill(name)
        time.sleep(4)
        btn = page.get_by_text("发消息", exact=False).first
        if btn.count():
            btn.click(force=True)
            time.sleep(4)
            return True
        candidate = page.get_by_text(name, exact=True).first
        if candidate.count() == 0:
            candidate = page.get_by_text(name, exact=False).first
        if candidate.count() == 0:
            return False
        candidate.click(force=True)
        time.sleep(3)
        btn = page.get_by_text("发消息", exact=False).first
        if btn.count():
            btn.click(force=True)
            time.sleep(3)
        return True
    except Exception as e:
        logger.info("搜索打开 %s 失败: %s", name, e)
        return False


def _locate_contact(page, name: str) -> bool:
    """尝试点击联系人并校验切换成功，最多重试 5 次。"""
    for attempt in range(5):
        try:
            target = _find_contact(page, name)
            if target.count():
                target.click(force=True, timeout=10000)
                time.sleep(random.uniform(2, 4))
                if _verify_in_conversation(page, name):
                    return True
            else:
                try:
                    page.mouse.move(200, 350)
                    page.mouse.wheel(0, 600)
                except Exception:
                    pass
                time.sleep(1.5)
        except Exception as e:
            logger.info("点击联系人 %s 异常: %s", name, str(e)[:100])
        time.sleep(random.uniform(1, 2))

    if _search_and_open(page, name):
        time.sleep(random.uniform(1, 3))
        return _verify_in_conversation(page, name)
    return False


# ── 消息输入与发送 ────────────────────────────────────────────────────────


def _type_and_send(page, input_box, msg_text: str) -> bool:
    """把文字输入输入框并按 Enter 发送，返回文字是否成功进入输入框。"""
    try:
        input_box.click()
        time.sleep(0.4)
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")
        time.sleep(0.3)
        page.keyboard.type(msg_text, delay=100)
        time.sleep(0.8)
        cur = input_box.inner_text() or ""
        if msg_text not in cur:
            logger.warning("文字未进入输入框，当前内容: %r", cur[:30])
            return False
        page.keyboard.press("Enter")
        return True
    except Exception as e:
        logger.info("输入/发送异常: %s", str(e)[:100])
        return False


def _wait_input_cleared(input_box, msg_text: str, wait: float = 8) -> bool:
    """消息发出后输入框应不再包含发送文字，以此确认真正发出。"""
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(1)
        try:
            cur = input_box.inner_text() or ""
            if msg_text not in cur:
                return True
        except Exception:
            pass
    return False


def _send_message(page, msg_text: str, dry_run: bool) -> tuple[bool, str]:
    """在当前会话中输入并发送消息，返回 (是否成功, 说明)。"""
    if detect_rate_limit(page):
        return False, "发送前检测到验证提示"

    input_box = page.locator('div[contenteditable="true"]').first
    try:
        if input_box.count() == 0 or input_box.bounding_box() is None:
            return False, "找不到聊天输入框"
        input_box.wait_for(state="visible", timeout=8000)
    except Exception:
        return False, "找不到聊天输入框"

    if dry_run:
        return True, "dry-run"

    if not _type_and_send(page, input_box, msg_text):
        return False, "文字未能输入到输入框"

    if _wait_input_cleared(input_box, msg_text, wait=8):
        return True, "ok"

    # 重试一次
    logger.warning("未检测到消息发出，重试一次")
    if detect_rate_limit(page):
        return False, "重试时检测到验证提示"
    if not _type_and_send(page, input_box, msg_text):
        return False, "重试时文字未能输入"
    if _wait_input_cleared(input_box, msg_text, wait=8):
        return True, "ok"
    return False, "发送后输入框未清空，消息可能未发出"


def send_to_contact(page, name: str, msg_text: str, dry_run: bool) -> tuple[bool, str]:
    """完整流程：定位好友 → 校验切换 → 发送消息。"""
    if not _locate_contact(page, name):
        return False, "未能切换到该好友会话（名字不在聊天列表，或页面结构变化）"
    if detect_rate_limit(page):
        return False, "检测到「操作频繁 / 安全验证」提示"
    return _send_message(page, msg_text, dry_run)


# ── 联系人同步 ────────────────────────────────────────────────────────────

_EXTRACT_JS = """
    () => {
        const out = [];
        const seen = new Set();
        
        // 尝试多种常见的抖音会话标题选择器
        const selectors = [
            '.conversationConversationItemtitle',
            '[class*="conversationConversationItemtitle"]',
            '[class*="Itemtitle"]',
            '[class*="Item-title"]',
            '[class*="item-title"]',
            '[class*="conversation-item-title"]'
        ];
        
        let titleElements = [];
        for (const sel of selectors) {
            const els = document.querySelectorAll(sel);
            if (els && els.length > 0) {
                titleElements = Array.from(els);
                break;
            }
        }
        
        // 兜底扫描左侧面板中所有会话容器
        if (titleElements.length === 0) {
            const items = document.querySelectorAll('[class*="conversation"], [class*="Conversation"], [class*="chat-item"], li');
            items.forEach(it => {
                const rect = it.getBoundingClientRect();
                if (rect.width > 50 && rect.left < 360) {
                    const titleEl = it.querySelector('[class*="title"], [class*="name"], span');
                    if (titleEl) titleElements.push(titleEl);
                }
            });
        }

        titleElements.forEach(t => {
            const name = (t.textContent || '').trim();
            if (!name || seen.has(name) || name.length > 40) return;
            if (name === '消息' || name === '私信' || name === '朋友私信' || name === '通知') return;
            seen.add(name);
            
            // 扫描父级附近节点中的火花标记
            let streak = '';
            let p = t.parentElement;
            for (let i = 0; i < 4 && p; i++) {
                const s = p.querySelector('[class*="Streak"], [class*="streak"], [class*="commonStreak"]');
                if (s) {
                    streak = (s.textContent || '').trim();
                    break;
                }
                p = p.parentElement;
            }
            out.push({ name: name, streak: streak });
        });
        return out;
    }
"""


def _open_chat_page(page) -> bool:
    """打开抖音私信页并等待加载，返回是否成功。"""
    for attempt in range(3):
        try:
            page.goto(CHAT_URL, timeout=90000, wait_until="domcontentloaded")
            return True
        except Exception as e:
            err_msg = str(e)
            logger.info("打开页面失败（第 %s 次）: %s", attempt + 1, err_msg[:80])
            # 对连接重置错误多等一会儿再重试
            if "ERR_CONNECTION_RESET" in err_msg or "ERR_CONNECTION_CLOSED" in err_msg:
                time.sleep(8)
            else:
                time.sleep(5)
    return False


def _scroll_and_extract(page, collected: list[dict], max_rounds: int = 20) -> None:
    """滚动聊天列表并提取联系人，直到没有新数据。"""
    for _ in range(max_rounds):
        data = page.evaluate(_EXTRACT_JS) or []
        new_items = [x for x in data if x not in collected]
        if new_items:
            collected.extend(new_items)
            stable = 0
        else:
            stable = getattr(_scroll_and_extract, "_stable", 0) + 1
            _scroll_and_extract._stable = stable
            if stable >= 2:
                break
        try:
            page.mouse.move(200, 350)
            page.mouse.wheel(0, 800)
        except Exception:
            pass
        page.wait_for_timeout(1200)


def fetch_chat_contacts(user_dir: Path = DATA_DIR, uid: str = "") -> dict:
    """从抖音私信页左侧聊天列表读取联系人（含火花天数），供网页端勾选。

    Args:
        user_dir: 用户数据目录（data/users/<uid>/）
        uid: 用户 ID，仅用于日志标记，方便区分是哪个用户的操作
    """
    _tag = f"[{uid}] " if uid else ""
    result = {"at": _now(), "names": [], "error": None}
    state_path = user_dir / "state.json"
    if not state_path.exists():
        result["error"] = "尚未上传登录态 state.json"
        logger.warning("%s尚未上传登录态 state.json", _tag)
        return result

    logger.info("%s正在获取联系人（state.json: %s 字节）...", _tag, state_path.stat().st_size)
    try:
        with worker.browser_slot():
            with open_browser(state_path) as (p, browser, context, page):
                if not _open_chat_page(page):
                    result["error"] = "无法打开抖音私信页面"
                    return result

                page.wait_for_timeout(10000)
                logged, why = check_login(page)
                if not logged:
                    result["error"] = why
                    logger.warning("%s登录态失效: %s", _tag, why)
                    return result

                collected: list[dict] = []
                for attempt in range(3):
                    try:
                        page.wait_for_selector(".conversationConversationItemtitle", timeout=45000)
                    except Exception:
                        logger.info("%s第 %s 次等待联系人列表超时", _tag, attempt + 1)

                    _scroll_and_extract._stable = 0
                    _scroll_and_extract(page, collected)

                    if collected:
                        break
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=90000)
                        page.wait_for_timeout(12000)
                    except Exception:
                        pass

                result["names"] = collected
                logger.info("%s已读取聊天列表联系人 %s 个", _tag, len(result["names"]))
    except Exception as e:
        logger.error("%s获取联系人异常: %s", _tag, e)
        result["error"] = f"获取联系人异常: {e}"
    return result


# ── 通道选择 ───────────────────────────────────────────────────────────────


def _b_channel_daily(user_dir: Path = DATA_DIR) -> tuple[str, int]:
    """通道 B 今日已发条数：优先 runtime 计数，跨天自动归零。"""
    today = datetime.now().astimezone().date().isoformat()
    rec = load_runtime(user_dir).get("b_channel_daily") or {}
    if rec.get("date") != today:
        return today, 0
    return today, int(rec.get("count", 0) or 0)


def compute_pending(user_dir: Path = DATA_DIR, cfg: dict | None = None) -> list[dict]:
    """预测本次运行会真实发送的名单（与 run_send 通道判定一致）。"""
    cfg = cfg or load_config(user_dir)
    entries = ledger.get_selected(user_dir)
    daily_limit = max(1, int(cfg.get("first_message_daily_limit", 1) or 1))
    _, creator_sent_today = _b_channel_daily(user_dir)
    allow_first = bool(cfg.get("allow_first_message"))
    pending: list[dict] = []
    for e in entries:
        if e.get("has_conversation"):
            pending.append({**e, "send_channel": "consumer"})
        elif allow_first and creator_sent_today < daily_limit:
            pending.append({**e, "send_channel": "creator"})
    return pending


# ── 主发送流程 ─────────────────────────────────────────────────────────────


def _send_consumer(page, entry: dict, msg: str, dry_run: bool, result: dict, user_dir: Path, _tag: str = "") -> None:
    """通道 A：consumer 重防护发送。"""
    name = entry["display_name"]
    ok, why = send_to_contact(page, name, msg, dry_run)
    if ok:
        result["ok"].append(name)
        ledger.confirm_join(user_dir, name)
        logger.info("%s已发送给 %s：%s", _tag, name, msg if not dry_run else "(干跑)")
    else:
        if entry.get("channel") == "creator":
            result["skipped"].append({
                "name": name,
                "reason": "consumer 定位失败（该好友为 creator-only），已降级跳过",
            })
            ledger.mark_no_consumer_conversation(user_dir, name)
        else:
            result["failed"].append({"name": name, "reason": why})
            logger.warning("%s发送给 %s 失败：%s", _tag, name, why)
            if detect_rate_limit(page):
                result["rate_limited"] = True
                logger.warning("%s疑似触发限流，停止本轮", _tag)
    if not dry_run:
        ledger.update_send_result(user_dir, name, ok, _now())


def _send_creator(entry: dict, msg: str, dry_run: bool, result: dict, p, user_dir: Path, state_path: Path, _tag: str = "") -> None:
    """通道 B：creator 首条消息。"""
    name = entry["display_name"]
    cfg = load_config(user_dir)
    allow_first = bool(cfg.get("allow_first_message"))
    daily_limit = max(1, int(cfg.get("first_message_daily_limit", 1) or 1))
    today, count = _b_channel_daily(user_dir)

    if not allow_first:
        result["skipped"].append({"name": name, "reason": "无会话且未开启「允许首条消息」"})
        return
    if count >= daily_limit:
        result["skipped"].append({
            "name": name,
            "reason": f"今日已发送首条消息 {count}/{daily_limit}",
        })
        return

    ok, why = creator_channel.send_first_message(entry, msg, dry_run, p, state_path=state_path)
    if ok:
        result["ok"].append(name)
        logger.info("%s通道 B 已发送给 %s：%s", _tag, name, msg if not dry_run else "(干跑)")
        if not dry_run:
            ledger.update_send_result(user_dir, name, True, _now(), via_creator=True)
            update_runtime(user_dir, b_channel_daily={"date": today, "count": count + 1})
    else:
        result["failed"].append({"name": name, "reason": f"通道B: {why}"})
        logger.warning("%s通道 B 发送给 %s 失败：%s", _tag, name, why)
        if "限流" in why or "停止" in why:
            result["rate_limited"] = True
            logger.warning("%s通道 B 触发限流，停止本轮", _tag)


def run_send(user_dir: Path = DATA_DIR, dry_run: bool = False, only_names: list[str] | None = None, uid: str = "") -> dict:
    """主入口：从好友台账读取勾选目标，逐个发送。

    Args:
        user_dir: 用户数据目录（data/users/<uid>/）
        dry_run: True=干跑不实际发送
        only_names: 仅发送指定昵称的好友
        uid: 用户 ID，仅用于日志标记
    """
    _tag = f"[{uid}] " if uid else ""
    cfg = load_config(user_dir)
    messages = cfg.get("messages") or ["🔥"]
    max_n = int(cfg.get("max_friends_per_run", 20) or 20)
    gap_min = max(1, int(cfg.get("send_gap_min", 6) or 6))
    gap_max = max(gap_min, int(cfg.get("send_gap_max", 12) or 12))
    state_path = user_dir / "state.json"

    result = {
        "at": _now(), "dry_run": bool(dry_run),
        "ok": [], "failed": [], "skipped": [],
        "logged_out": False, "rate_limited": False,
    }

    if not state_path.exists():
        result["failed"].append({"name": "_system", "reason": "尚未上传登录态 state.json"})
        return result

    targets = ledger.get_selected(user_dir)
    if not targets and cfg.get("friends"):
        stats = ledger.import_config_friends(user_dir, cfg["friends"])
        logger.info("%s已从 config.friends 迁移进台账：新增 %s 人，勾选 %s 人",
                     _tag, stats["added"], stats["selected"])
        targets = ledger.get_selected(user_dir)
    if only_names is not None:
        targets = [t for t in targets if t.get("display_name") in only_names]
    targets = targets[:max_n] if max_n > 0 else targets

    if not targets:
        logger.info("%s未配置任何好友，跳过发送", _tag)
        return result

    try:
        with worker.browser_slot():
            with open_browser(state_path) as (p, browser, context, page):
                if not _open_chat_page(page):
                    result["failed"].append({"name": "_system", "reason": "无法打开抖音私信页面"})
                    return result

                time.sleep(8)
                logged, why = check_login(page)
                if not logged:
                    result["logged_out"] = True
                    result["failed"].append({"name": "_system", "reason": why})
                    _screenshot(page)
                    return result

                logger.info("%s待发送好友 %s 人，dry_run=%s", _tag, len(targets), dry_run)
                for entry in targets:
                    msg = build_message(messages, last_sent_msg=str(entry.get("last_msg", "")))
                    if entry.get("has_conversation"):
                        _send_consumer(page, entry, msg, dry_run, result, user_dir, _tag=_tag)
                    else:
                        _send_creator(entry, msg, dry_run, result, p, user_dir, state_path, _tag=_tag)

                    if result["rate_limited"]:
                        break
                    time.sleep(random.uniform(gap_min, gap_max))
    except Exception as e:
        logger.error("%s运行异常: %s", _tag, e)
        result["failed"].append({"name": "_system", "reason": f"运行异常: {e}"})
    return result


HOME_URL = "https://www.douyin.com/"

_HTTP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

NICKNAME_CACHE_TTL = 7 * 24 * 3600


def _parse_self_info_from_html(html: str) -> dict | None:
    """从抖音首页 HTML 内嵌的 RENDER_DATA 中解析当前登录用户信息。

    首页在登录态有效时会内嵌 URL 编码的 JSON：`"isLogin":true,"info":{...}`，
    info 中含 nickname / avatarUrl 等字段，无需接口签名即可提取。
    """
    m = re.search(r'isLogin(?:%22%3A|"\s*:\s*)(?:%20|\s)*true', html)
    if not m:
        return None
    idx = m.end()
    chunk = unquote(html[idx: idx + 12000])
    m = re.search(r'"info"\s*:\s*\{', chunk)
    if not m:
        return None
    start = m.end() - 1
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(chunk)):
        ch = chunk[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(chunk[start: i + 1])
                except Exception:
                    return None
    return None


def refresh_douyin_account_info(user_dir: Path = DATA_DIR, uid: str = "") -> dict:
    """带登录态请求抖音首页，抓取当前登录用户的昵称/头像并缓存到 runtime.json。

    抖音新版登录态已不再下发 user_info Cookie，改用此方法在线获取。
    """
    _tag = f"[{uid}] " if uid else ""
    state_path = user_dir / "state.json"
    if not state_path.exists():
        return {"ok": False, "reason": "no_state"}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cookies = data.get("cookies", [])
        elif isinstance(data, list):
            cookies = data
        else:
            cookies = []
        cookie_header = "; ".join(
            f"{c.get('name')}={c.get('value')}"
            for c in cookies
            if isinstance(c, dict) and c.get("name") and c.get("value")
            and "douyin.com" in (c.get("domain") or "")
        )
        if not cookie_header:
            return {"ok": False, "reason": "no_cookie"}
        resp = requests.get(
            HOME_URL,
            headers={
                "User-Agent": _HTTP_UA,
                "Cookie": cookie_header,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
            timeout=(5, 15),
        )
        info = _parse_self_info_from_html(resp.text or "")
        nickname = (info or {}).get("nickname")
        if not nickname:
            update_runtime(user_dir, douyin_account_attempt_at=_now())
            return {"ok": False, "reason": "not_logged_in"}
        fields = {
            "douyin_nickname": nickname,
            "douyin_avatar_url": (info or {}).get("avatarUrl"),
            "douyin_account_at": _now(),
            "douyin_account_attempt_at": _now(),
        }
        update_runtime(user_dir, **fields)
        logger.info("%s已获取抖音账号昵称: %s", _tag, nickname)
        return {"ok": True, **fields}
    except Exception as e:
        logger.warning("%s获取抖音账号信息失败: %s", _tag, str(e)[:120])
        return {"ok": False, "reason": "error"}


def _cached_account_info(user_dir: Path) -> dict | None:
    try:
        rt = load_runtime(user_dir)
    except Exception:
        return None
    nickname = rt.get("douyin_nickname")
    if not nickname:
        return None
    return {"nickname": nickname, "avatar_url": rt.get("douyin_avatar_url")}


def nickname_needs_refresh(user_dir: Path = DATA_DIR) -> bool:
    """昵称缓存缺失、无时间戳或超过 TTL 时需要重新抓取。

    无昵称但近期已确认过「登录态失效」时不重复抓取，避免管理页每次加载都请求抖音。
    """
    try:
        rt = load_runtime(user_dir)
    except Exception:
        return True

    def _age(key: str) -> float | None:
        try:
            at = datetime.fromisoformat(str(rt.get(key)))
        except Exception:
            return None
        return (datetime.now().astimezone() - at).total_seconds()

    if not rt.get("douyin_nickname"):
        age = _age("douyin_account_attempt_at")
        return age is None or age > NICKNAME_CACHE_TTL
    age = _age("douyin_account_at")
    return age is None or age > NICKNAME_CACHE_TTL


def get_douyin_account_info(user_dir: Path = DATA_DIR) -> dict:
    """从 state.json 中提取抖音账号标识信息，用于在前端展示当前登录态归属。

    提取 uid_tt / sessionid 的前几位作为账号指纹，方便用户确认是否上传了正确的登录态。
    昵称/头像优先取 user_info Cookie（新版登录态已无此 Cookie），取不到时回退到
    runtime.json 中缓存的 refresh_douyin_account_info 抓取结果。本函数只做本地读取，
    不发起网络请求。
    """
    state_path = user_dir / "state.json"
    if not state_path.exists():
        return {
            "has_state": False,
            "uid_tt": None,
            "sessionid_prefix": None,
            "nickname": None,
            "avatar_url": None,
        }

    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cookies = data.get("cookies", [])
        elif isinstance(data, list):
            cookies = data
        else:
            cookies = []
        uid_tt = None
        sessionid_prefix = None
        nickname = None
        avatar_url = None
        for c in cookies:
            if not isinstance(c, dict):
                continue
            name = c.get("name", "")
            value = c.get("value", "")
            if name == "uid_tt" and value:
                uid_tt = value
            elif name == "sessionid" and value:
                sessionid_prefix = value[:12]
            elif name == "user_info" and value:
                try:
                    info = json.loads(value)
                    nickname = info.get("nickname") or nickname
                    avatar_url = info.get("avatarUrl") or avatar_url
                except (json.JSONDecodeError, TypeError):
                    pass
        if not nickname:
            cached = _cached_account_info(user_dir)
            if cached:
                nickname = cached.get("nickname")
                avatar_url = avatar_url or cached.get("avatar_url")
        return {
            "has_state": True,
            "uid_tt": uid_tt,
            "sessionid_prefix": sessionid_prefix,
            "nickname": nickname,
            "avatar_url": avatar_url,
        }
    except Exception:
        return {
            "has_state": False,
            "uid_tt": None,
            "sessionid_prefix": None,
            "nickname": None,
            "avatar_url": None,
        }


# 别名兼容
sync_contacts = fetch_chat_contacts
