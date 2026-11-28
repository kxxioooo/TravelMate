"""跨会话历史检索(任务书 §4.4)。

方案(刻意保持轻量、可离线测试):
    MySQL owner-scoped 候选  →  中文分词(jieba)+ 英文小写化
    →  BM25 词法分 + 查询覆盖率 + 时间衰减  →  提取式证据摘要

这不是语义向量检索:同义改写可能召回不到。因此:
- 先要求"真实词交集"才进入排序,避免只靠"旅游"这类通用词命中;
- 小语料下 BM25 的 IDF 可能为负,所以**不**用原始分数 > 0 当唯一门槛,
  而是按候选集 min-max 归一化后再加权;
- 失败一律返回空列表并记录非内容日志,绝不影响正常聊天。
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy.orm import Session

from app.services.memory import repository

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# 配置(默认值与 .env 里的 MEMORY_* 保持一致,由调用方传入覆盖)
# --------------------------------------------------------------------------- #
DEFAULT_TOP_K = 5
DEFAULT_PER_CONVERSATION_LIMIT = 2
DEFAULT_EXCERPT_MAX_CHARS = 300
DEFAULT_LOOKBACK_DAYS = 180
DEFAULT_CANDIDATE_LIMIT = 500

#: 加权系数(任务书 §4.4 建议值,须用真实查询验证后再调)
WEIGHT_LEXICAL = 0.70
WEIGHT_COVERAGE = 0.20
WEIGHT_RECENCY = 0.10

#: 覆盖率下限:低于它认为"只是撞了通用词"
MIN_COVERAGE = 0.15
#: 时间衰减半衰期(天)
RECENCY_HALF_LIFE_DAYS = 90.0

#: 代词/指代:出现时用最近两条用户消息补全查询
_PRONOUNS = ("这里", "那里", "这个地方", "那个地方", "它", "该城市", "this city", "there")

_STOPWORDS = {
    # 中文虚词/泛词
    "的", "了", "是", "在", "和", "与", "或", "也", "都", "就", "还", "很", "太",
    "我", "你", "他", "她", "它", "我们", "你们", "他们", "自己",
    "这", "那", "这个", "那个", "这些", "那些", "什么", "怎么", "怎样", "如何",
    "吗", "呢", "吧", "啊", "呀", "一下", "一些", "可以", "能够", "需要", "想",
    "旅游", "旅行", "玩", "去", "来", "有", "没有", "一个", "这次",
    # 英文功能词
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "to", "of", "in",
    "on", "at", "for", "with", "and", "or", "but", "if", "then", "that", "this",
    "i", "you", "he", "she", "it", "we", "they", "my", "your", "their",
    "do", "does", "did", "can", "could", "would", "should", "will",
    "what", "how", "where", "when", "which", "who", "please", "travel", "trip",
}

#: 否定词必须保留,否则"不吃辣"会被当成"吃辣"
_NEGATIONS = {
    "不", "没", "没有", "无", "别", "非", "未", "不要", "不吃", "不去", "不想",
    "not", "no", "never", "without", "don't", "doesn't", "didn't", "avoid",
}

_CJK = re.compile(r"[\u4e00-\u9fff]")
_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9'\-]*|\d+(?:\.\d+)?")
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？；!?;\n])")

#: 城市/省份名属于"低信息词":只共享地点名不足以判定相关(任务书 §4.4 明确要求
#: "今天成都天气"不能因为出现"成都"就把旧旅行偏好召回)。
_LOCATION_TOKENS: Optional[set[str]] = None


def _location_tokens() -> set[str]:
    global _LOCATION_TOKENS
    if _LOCATION_TOKENS is not None:
        return _LOCATION_TOKENS

    names: set[str] = set()
    try:
        from app.services import city_catalog_service

        for record in city_catalog_service.load_city_catalog().records:
            for value in (
                record.city_name,
                record.city_name_en,
                record.pinyin,
                record.province,
                record.province_en,
            ):
                if value:
                    names.add(unicodedata.normalize("NFKC", value).casefold())
    except Exception:  # noqa: BLE001 - 目录不可用时退化为空集合
        names = set()

    _LOCATION_TOKENS = names
    return names


@dataclass(frozen=True)
class HistoryHit:
    """一条检索命中的历史证据(可直接序列化给模型,不含内部字段)。"""

    message_id: int
    conversation_id: int
    created_at: Optional[datetime]
    excerpt: str
    score: float

    def to_payload(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "conversation_id": self.conversation_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "excerpt": self.excerpt,
            "score": round(self.score, 4),
        }


# --------------------------------------------------------------------------- #
# 分词
# --------------------------------------------------------------------------- #
def _load_jieba():
    """延迟导入 jieba(首次加载要建前缀词典,约 1 秒),并压低它的日志。"""
    try:
        import jieba

        jieba.setLogLevel(logging.WARNING)
        return jieba
    except Exception:  # noqa: BLE001 - 没装 jieba 时退化为字符二元组
        return None


_JIEBA = _load_jieba()


def tokenize(text: Any, locale: Optional[str] = None) -> list[str]:
    """NFKC + casefold 后切成检索词;保留否定词与数字,去掉停用词。"""
    if text is None:
        return []
    normalized = unicodedata.normalize("NFKC", str(text)).casefold()
    normalized = normalized.replace("\u3000", " ")

    tokens: list[str] = []

    if _JIEBA is not None:
        for raw in _JIEBA.cut(normalized):
            piece = raw.strip()
            if not piece:
                continue
            if _CJK.search(piece):
                # 纯汉字片段:整体保留(否定词优先)
                if piece in _NEGATIONS or (piece not in _STOPWORDS and len(piece) >= 1):
                    tokens.append(piece)
                continue
            tokens.extend(_ascii_tokens(piece))
    else:
        # 退路:中文按二元组切,英文按单词切
        for match in _CJK.finditer(normalized):
            tokens.append(match.group(0))
        tokens.extend(_ascii_tokens(normalized))

    # 英文单词/数字单独再扫一遍,避免被 jieba 把 "300元" 粘在一起
    tokens.extend(_ascii_tokens(normalized))

    seen: set[str] = set()
    result: list[str] = []
    for token in tokens:
        if not token or token in seen:
            continue
        if token in _NEGATIONS:
            seen.add(token)
            result.append(token)
            continue
        if token in _STOPWORDS:
            continue
        if len(token) == 1 and not _CJK.search(token) and not token.isdigit():
            continue
        seen.add(token)
        result.append(token)
    return result


def _ascii_tokens(piece: str) -> list[str]:
    return [match.group(0) for match in _WORD.finditer(piece)]


# --------------------------------------------------------------------------- #
# 查询构造
# --------------------------------------------------------------------------- #
def build_search_query(
    question: str,
    recent_history: Optional[Sequence[dict]] = None,
    city_tags: Optional[Sequence[Any]] = None,
) -> str:
    """用当前问题构造检索查询。

    - 当前问题永远优先;
    - 只在"有指代词或问题过短"时,才用最近两条**用户**消息补全;
    - 城市标签仅在问题里没出现城市时追加(软提示,不是硬过滤)。
    """
    base = (question or "").strip()
    parts = [base] if base else []

    lowered = base.casefold()
    needs_context = len(base) <= 8 or any(word in lowered for word in _PRONOUNS)

    if needs_context and recent_history:
        user_turns = [
            str(turn.get("content") or "")
            for turn in recent_history
            if str(turn.get("role") or "") == "user"
        ]
        for content in user_turns[-2:]:
            if content.strip():
                parts.append(content.strip())

    if city_tags:
        names = []
        for tag in city_tags:
            name = tag.get("city_name") if isinstance(tag, dict) else tag
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
        for name in names:
            if name.casefold() not in lowered:
                parts.append(name)

    return " ".join(parts)


# --------------------------------------------------------------------------- #
# 排序
# --------------------------------------------------------------------------- #
def _bm25_scores(query_tokens: Sequence[str], docs: Sequence[Sequence[str]]) -> list[float]:
    """BM25Okapi;语料太小或无有效词时返回全 0(交给覆盖率兜底)。"""
    if not docs or not query_tokens:
        return [0.0] * len(docs)
    try:
        from rank_bm25 import BM25Okapi
    except Exception:  # noqa: BLE001 - 没装就纯靠覆盖率
        return [0.0] * len(docs)

    try:
        bm25 = BM25Okapi([list(doc) or [""] for doc in docs])
        raw = list(bm25.get_scores(list(query_tokens)))
    except Exception:  # noqa: BLE001 - 空文档等异常一律降级
        return [0.0] * len(docs)
    return [float(value) for value in raw]


def _normalize(values: Sequence[float]) -> list[float]:
    """min-max 归一化;全相等时统一给 1.0(全 0 则给 0)。"""
    if not values:
        return []
    low, high = min(values), max(values)
    if math.isclose(high, low):
        return [1.0 if not math.isclose(high, 0.0) else 0.0 for _ in values]
    return [(value - low) / (high - low) for value in values]


def _recency(created_at: Optional[datetime], now: datetime) -> float:
    """时间权重:exp(-age_days / 90),越新越接近 1。"""
    if created_at is None:
        return 0.0
    age_days = max(0.0, (now - created_at).total_seconds() / 86400.0)
    return math.exp(-age_days / RECENCY_HALF_LIFE_DAYS)


@dataclass(frozen=True)
class _Scored:
    candidate: repository.HistoryCandidate
    lexical: float
    coverage: float
    recency: float

    @property
    def score(self) -> float:
        return (
            WEIGHT_LEXICAL * self.lexical
            + WEIGHT_COVERAGE * self.coverage
            + WEIGHT_RECENCY * self.recency
        )


def rank_candidates(
    query: str,
    candidates: Sequence[repository.HistoryCandidate],
    now: Optional[datetime] = None,
    *,
    top_k: int = DEFAULT_TOP_K,
    per_conversation_limit: int = DEFAULT_PER_CONVERSATION_LIMIT,
) -> list[_Scored]:
    """BM25 + 覆盖率 + 时间衰减排序,并做 TopK / 每会话上限截断。"""
    if not query or not candidates:
        return []

    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    query_tokens = tokenize(query)
    if not query_tokens:
        return []

    query_set = set(query_tokens)
    locations = _location_tokens()
    #: 去掉城市/省份名之后剩下的"有信息量"的查询词
    informative = {token for token in query_set if token not in locations}
    docs = [tokenize(candidate.content) for candidate in candidates]
    lexical_raw = _bm25_scores(query_tokens, docs)
    lexical_norm = _normalize(lexical_raw)

    scored: list[_Scored] = []
    for index, candidate in enumerate(candidates):
        doc_tokens = set(docs[index])
        # 必须有真实词交集,否则只是"撞了通用词"
        if not (query_set & doc_tokens):
            continue
        # 只共享城市名不算相关:例如"今天成都天气"不能召回旧的成都旅行偏好
        if informative and not (informative & doc_tokens):
            continue
        coverage = len(query_set & doc_tokens) / max(1, len(query_set))
        if coverage < MIN_COVERAGE:
            continue
        scored.append(
            _Scored(
                candidate=candidate,
                lexical=lexical_norm[index],
                coverage=coverage,
                recency=_recency(candidate.created_at, now),
            )
        )

    # 稳定排序:分数降序 → 时间降序 → id 降序
    scored.sort(
        key=lambda item: (
            -item.score,
            -(item.candidate.created_at.timestamp() if item.candidate.created_at else 0.0),
            -item.candidate.message_id,
        )
    )

    selected: list[_Scored] = []
    per_conversation: dict[int, int] = {}
    for item in scored:
        bucket = per_conversation.get(item.candidate.conversation_id, 0)
        if bucket >= per_conversation_limit:
            continue
        per_conversation[item.candidate.conversation_id] = bucket + 1
        selected.append(item)
        if len(selected) >= top_k:
            break
    return selected


# --------------------------------------------------------------------------- #
# 证据摘要
# --------------------------------------------------------------------------- #
def extract_evidence(hit: repository.HistoryCandidate, query: str, max_chars: int = 300) -> str:
    """从命中消息里截取"与查询相关"的原句(+邻近句),不生成任何新事实。"""
    content = (hit.content or "").strip()
    if not content:
        return ""
    if len(content) <= max_chars:
        return content

    query_tokens = set(tokenize(query))
    sentences = [part.strip() for part in _SENTENCE_SPLIT.split(content) if part.strip()]
    if not sentences:
        return content[:max_chars]

    def overlap(sentence: str) -> int:
        return len(query_tokens & set(tokenize(sentence)))

    best_index = max(range(len(sentences)), key=lambda i: (overlap(sentences[i]), -i))

    picked: list[str] = []
    total = 0
    # 先放最相关那句,再向前后补邻近句,直到用满预算
    for offset in range(len(sentences)):
        for index in (best_index - offset, best_index + offset):
            if index < 0 or index >= len(sentences) or sentences[index] in picked:
                continue
            piece = sentences[index]
            if total + len(piece) > max_chars and picked:
                continue
            picked.append(piece)
            total += len(piece)
        if total >= max_chars:
            break

    ordered = [sentence for sentence in sentences if sentence in picked]
    return "".join(ordered)[:max_chars]


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #
def retrieve(
    db: Session,
    user_id: int,
    conversation_id: Optional[int],
    question: str,
    *,
    recent_history: Optional[Sequence[dict]] = None,
    city_tags: Optional[Sequence[Any]] = None,
    settings_snapshot: Optional[repository.SettingsSnapshot] = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    candidate_limit: int = DEFAULT_CANDIDATE_LIMIT,
    top_k: int = DEFAULT_TOP_K,
    per_conversation_limit: int = DEFAULT_PER_CONVERSATION_LIMIT,
    excerpt_max_chars: int = DEFAULT_EXCERPT_MAX_CHARS,
) -> list[HistoryHit]:
    """跨会话历史检索总入口。

    任一步失败都返回空列表(并记录不含内容的日志),绝不让聊天 500。
    """
    try:
        snapshot = settings_snapshot or repository.get_settings_snapshot(db, user_id)
        if not snapshot.history_enabled:
            return []

        # 显式回顾("我以前说过什么")允许扩大窗口,但仍有硬上限
        widened = _is_explicit_recall(question)
        days = 365 if widened else lookback_days
        limit = min(1000, candidate_limit * 2) if widened else candidate_limit

        candidates = repository.fetch_history_candidates(
            db,
            user_id,
            conversation_id,
            since_days=days,
            limit=limit,
            since_message_id=snapshot.history_start_message_id,
        )
        if not candidates:
            return []

        query = build_search_query(question, recent_history, city_tags)
        ranked = rank_candidates(
            query,
            candidates,
            top_k=max(top_k, DEFAULT_TOP_K if widened else top_k),
            per_conversation_limit=per_conversation_limit,
        )
        if not ranked:
            return []

        return [
            HistoryHit(
                message_id=item.candidate.message_id,
                conversation_id=item.candidate.conversation_id,
                created_at=item.candidate.created_at,
                excerpt=extract_evidence(item.candidate, query, excerpt_max_chars),
                score=item.score,
            )
            for item in ranked
        ]
    except Exception:  # noqa: BLE001 - 检索绝不影响正常聊天
        logger.warning("history retrieval failed", exc_info=False)
        return []


def _is_explicit_recall(question: str) -> bool:
    text = (question or "").casefold()
    return any(
        marker in text
        for marker in ("之前", "以前", "上次", "上次说", "记得", "说过", "earlier", "before", "last time", "remember")
    )
