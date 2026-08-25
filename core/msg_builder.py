"""智能消息文案构建与防风控轮换引擎 (融合 SparkFlow 消息生成能力)

支持：
1. 静态文案池随机抽取；
2. 动态一言 API（Hitokoto：诗词、名句、文学、动漫、哲学）；
3. 防连续重复算法（同一好友不连续两天发送相同文案）；
4. 节日与时间变量自动填充（如 [日期]、[时间]、[一言]）。
"""

from __future__ import annotations

import logging
import random
from datetime import datetime
from typing import List, Optional

import requests

logger = logging.getLogger("douyin-cloud-streak")

HITOKOTO_API = "https://v1.hitokoto.cn/?c=d&c=i&c=k&c=a&c=b&c=h"  # 文学/诗词/哲学/动画/漫画/影视


def fetch_hitokoto() -> str:
    """请求一言 API 获取一句优美的名言/诗词，失败时返回随机温馨问候。"""
    try:
        resp = requests.get(HITOKOTO_API, timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            quote = data.get("hitokoto", "").strip()
            source = data.get("from", "").strip()
            if quote:
                if source and source != "未知":
                    return f"{quote} ——「{source}」"
                return quote
    except Exception as e:
        logger.debug("请求一言 API 超时或失败: %s", e)

    fallbacks = [
        "今天也要元气满满哦 🔥",
        "保持热爱，奔赴山海 🔥",
        "生活明朗，万物可爱 🔥",
        "愿所有的美好都如期而至 🔥",
        "晚安，愿好梦常伴 ✨",
    ]
    return random.choice(fallbacks)


def render_template(template: str) -> str:
    """渲染消息模板，替换变量。"""
    msg = template.strip()
    now = datetime.now()

    if "[日期]" in msg or "[date]" in msg.lower():
        date_str = now.strftime("%m月%d日")
        msg = msg.replace("[日期]", date_str).replace("[date]", date_str)

    if "[时间]" in msg or "[time]" in msg.lower():
        time_str = now.strftime("%H:%M")
        msg = msg.replace("[时间]", time_str).replace("[time]", time_str)

    if "[一言]" in msg or "[API]" in msg or "[api]" in msg:
        quote = fetch_hitokoto()
        msg = msg.replace("[一言]", quote).replace("[API]", quote).replace("[api]", quote)

    return msg.strip()


def build_message(templates: List[str], last_sent_msg: str = "") -> str:
    """从模板池中选择一条消息，并尽量避免与上次发送的内容相同。"""
    if not templates:
        templates = ["🔥 续火花", "[一言]"]

    # 预渲染所有候选
    candidates = []
    for t in templates:
        rendered = render_template(t)
        if rendered:
            candidates.append(rendered)

    if not candidates:
        return "🔥 续火花"

    # 过滤掉与上次相同的消息
    diff_candidates = [m for m in candidates if m != last_sent_msg]
    if diff_candidates:
        return random.choice(diff_candidates)

    return random.choice(candidates)
