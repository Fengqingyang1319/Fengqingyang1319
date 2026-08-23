#!/usr/bin/env python3
"""财经新闻情绪分析 v1.0 — 仅作参考，不直接决定交易

设计原则（用户明确要求）：
  - 新闻情绪只是调整方向判断的参考之一
  - 最终决策必须经 K线形态 + 成交量 二次验证
  - 新闻不会单独触发开仓/平仓
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

import requests

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
logger = logging.getLogger("auto_trading.news_analyzer")

# 每小时允许的新闻 API 请求次数
MAX_REQUESTS_PER_HOUR = 10


# ============================================================
# 数据类型
# ============================================================

@dataclass
class NewsItem:
    title: str
    source: str
    url: str = ""
    published_at: str = ""
    sentiment: float = 0.0        # -1.0(极度利空) ~ +1.0(极度利好)
    relevance: float = 0.0        # 0~1 与加密市场相关度


@dataclass
class NewsSentiment:
    """新闻情绪汇总 — 输入给 AI 优化器做方向参考"""
    overall_sentiment: float = 0.0       # 综合情绪: -1(恐慌) ~ +1(贪婪)
    confidence: float = 0.0             # 置信度: 0~1 (新闻量越丰富越可信)
    key_topics: list = field(default_factory=list)   # 关键话题
    hawkish_dovish: str = "neutral"     # 鹰派/鸽派/neutral
    summary: str = ""                   # 一句话总结
    items: list = field(default_factory=list)       # 原始新闻列表(最多10条)


# ============================================================
# 关键词体系
# ============================================================

# 鹰派关键词（利空风险资产）
HAWKISH_KEYWORDS = [
    "rate hike", "tighten", "hawkish", "inflation", "CPI hot",
    "taper", "quantitative tightening", "recession risk",
    "tariff", "trade war", "sanction", "crackdown",
    "interest rate increase", "fed raise",
]

# 鸽派关键词（利好风险资产）
DOVISH_KEYWORDS = [
    "rate cut", "ease", "dovish", "QE", "stimulus",
    "soft landing", "pause rate", "liquidity injection",
    "bullish crypto", "ETF approved", "institutional adoption",
    "de-regulation", "pro-crypto",
]

# 高影响关键词（直接触发新闻熔断）
HIGH_IMPACT_KEYWORDS = [
    "emergency rate", "market crash", "bank failure",
    "Trump tariff 25%", "ban crypto", "China ban",
    "Fed emergency meeting", "black swan",
]

# 目标新闻源（免费 RSS）
NEWS_SOURCES = [
    {"name": "CoinDesk", "url": "https://www.coindesk.com/arc/outboundfeeds/news-rss/", "type": "rss"},
    {"name": "Cointelegraph", "url": "https://cointelegraph.com/rss", "type": "rss"},
    {"name": "Reuters Markets", "url": "https://www.reutersagency.com/feed/", "type": "rss"},
]


# ============================================================
# 分析器
# ============================================================

class NewsAnalyzer:
    """财经新闻分析器 — 参考层"""

    def __init__(self):
        self._last_analysis: Optional[NewsSentiment] = None
        self._last_time: float = 0
        self._request_count: int = 0
        self._hour_start: float = time.time()

    def analyze(self) -> NewsSentiment:
        """
        拉取新闻并分析情绪。
        缓存 30 分钟，超时后重新拉取。
        """
        # 缓存检查
        if self._last_analysis and (time.time() - self._last_time) < 1800:
            return self._last_analysis

        # 频率限制
        if not self._check_rate_limit():
            logger.warning("新闻 API 频率限制，使用缓存结果")
            if self._last_analysis:
                self._last_analysis.confidence *= 0.5
                return self._last_analysis
            return NewsSentiment()

        items = self._fetch_news()
        sentiment = self._compute_sentiment(items)
        self._last_analysis = sentiment
        self._last_time = time.time()
        return sentiment

    def _check_rate_limit(self) -> bool:
        now = time.time()
        if now - self._hour_start > 3600:
            self._request_count = 0
            self._hour_start = now
        if self._request_count >= MAX_REQUESTS_PER_HOUR:
            return False
        self._request_count += 1
        return True

    def _fetch_news(self) -> list:
        """从多个 RSS 源拉取新闻"""
        all_items = []
        for source in NEWS_SOURCES:
            try:
                items = self._fetch_rss(source["url"], source["name"])
                all_items.extend(items)
            except Exception as e:
                logger.debug(f"新闻源 {source['name']} 拉取失败: {e}")
        return all_items

    def _fetch_rss(self, url: str, source_name: str) -> list:
        """解析 RSS feed"""
        try:
            resp = requests.get(url, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
            }, timeout=15)
            resp.raise_for_status()
            content = resp.text
        except Exception:
            return []

        items = []
        try:
            import xml.etree.ElementTree as ET
            root = ET.fromstring(content)

            # RSS 2.0
            for item in root.iter("item"):
                title = ""
                pub_date = ""
                link = ""
                for child in item:
                    if child.tag == "title":
                        title = (child.text or "").strip()
                    elif child.tag in ("pubDate", "published"):
                        pub_date = (child.text or "").strip()
                    elif child.tag == "link":
                        link = (child.text or "").strip()
                if title:
                    items.append({
                        "title": title, "source": source_name,
                        "url": link, "published_at": pub_date,
                    })
        except Exception:
            pass

        # 只保留最近 6 小时的新闻
        cutoff = datetime.now() - timedelta(hours=6)
        filtered = []
        for item in items:
            # 粗略过滤：检查是否包含财经关键词
            title_lower = item["title"].lower()
            if any(kw.lower() in title_lower for kw in 
                   ["fed", "trump", "cpi", "rate", "btc", "bitcoin", "crypto",
                    "tariff", "economy", "market", "inflation", "recession",
                    "dollar", "treasury", "congress", "sec", "european",
                    "china", "bank", "stock", "nasdaq", "sp500"]):
                filtered.append(item)
            if len(filtered) >= 15:
                break
        return filtered

    def _compute_sentiment(self, items: list) -> NewsSentiment:
        """计算新闻情绪"""
        if not items:
            return NewsSentiment(
                overall_sentiment=0, confidence=0,
                summary="无最新财经新闻"
            )

        hawkish_count = 0
        dovish_count = 0
        high_impact_alerts = []
        topics = set()
        news_list = []

        for item in items[:15]:
            title_lower = item["title"].lower()
            title_upper = item["title"].upper()

            # 检测鹰派/鸽派
            is_hawkish = any(kw.lower() in title_lower for kw in HAWKISH_KEYWORDS)
            is_dovish = any(kw.lower() in title_lower for kw in DOVISH_KEYWORDS)

            if is_hawkish and not is_dovish:
                hawkish_count += 1
                sentiment = -0.6
            elif is_dovish and not is_hawkish:
                dovish_count += 1
                sentiment = 0.6
            elif is_hawkish and is_dovish:
                sentiment = 0.0
            else:
                sentiment = 0.0

            # 检测高影响事件
            for kw in HIGH_IMPACT_KEYWORDS:
                if kw.lower() in title_lower:
                    high_impact_alerts.append(f"⚠️ 高影响事件: {item['title'][:80]}")
                    sentiment = sentiment * 2.0 if sentiment != 0 else -0.8
                    break

            # 提取话题
            for kw in ["fed", "trump", "cpi", "rate", "tariff", "china",
                        "bitcoin", "ethereum", "sec", "treasury", "recession"]:
                if kw in title_lower:
                    topics.add(kw.upper() if kw == "cpi" or kw == "sec" else kw.title())

            news_list.append(NewsItem(
                title=item["title"], source=item.get("source", ""),
                url=item.get("url", ""),
                published_at=item.get("published_at", ""),
                sentiment=round(sentiment, 2),
                relevance=0.7 if (is_hawkish or is_dovish) else 0.3,
            ))

        # 综合情绪
        total = hawkish_count + dovish_count
        if total > 0:
            overall = (dovish_count - hawkish_count) / total
        else:
            overall = 0.0

        confidence = min(total / 5, 1.0)

        # 鹰鸽判定
        if overall < -0.2:
            hd = "hawkish"
        elif overall > 0.2:
            hd = "dovish"
        else:
            hd = "neutral"

        # 生成总结
        summaries = []
        if hawkish_count > dovish_count:
            summaries.append(f"偏鹰派({hawkish_count}条利空 vs {dovish_count}条利好)")
        elif dovish_count > hawkish_count:
            summaries.append(f"偏鸽派({dovish_count}条利好 vs {hawkish_count}条利空)")
        else:
            summaries.append("中性")
        if high_impact_alerts:
            summaries.append(f"高影响事件:{len(high_impact_alerts)}个")
        if topics:
            summaries.append(f"话题:{','.join(list(topics)[:5])}")

        return NewsSentiment(
            overall_sentiment=round(overall, 2),
            confidence=round(confidence, 2),
            key_topics=list(topics),
            hawkish_dovish=hd,
            summary="; ".join(summaries),
            items=news_list[:10],
        )

    def check_news_circuit_breaker(self) -> tuple:
        """
        检查是否需要新闻熔断。
        Returns: (triggered: bool, reason: str)
        """
        sentiment = self.analyze()
        if sentiment.overall_sentiment < -0.6 and sentiment.confidence > 0.5:
            return True, f"新闻情绪极度恐慌({sentiment.overall_sentiment})，建议暂停开新仓"
        # 检查是否有高影响事件
        for item in sentiment.items:
            for kw in HIGH_IMPACT_KEYWORDS:
                if kw.lower() in item.title.lower():
                    return True, f"高影响事件: {item.title[:60]}"
        return False, ""


# ============================================================
# 全局单例
# ============================================================

_news_analyzer: Optional[NewsAnalyzer] = None


def get_news_analyzer() -> NewsAnalyzer:
    global _news_analyzer
    if _news_analyzer is None:
        _news_analyzer = NewsAnalyzer()
    return _news_analyzer
