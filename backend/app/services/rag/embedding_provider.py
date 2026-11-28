"""文本向量化(任务书《RAG》§6.5 / §3)。

两种实现,由 ``RAG_EMBEDDING_PROVIDER`` **显式**选择:

1. ``bge-m3``(默认,生产用):本地 FlagEmbedding + BAAI/bge-m3,dense 1024 维。
   首次使用会下载约 2.3GB 权重,需要足够内存与磁盘。
2. ``hash``(**离线降级**,只给测试/CI 用):对分词结果做确定性哈希投影,
   维度可配。它**没有语义能力** —— 只保证"同样输入得到同样向量"、
   让入库/检索/排序的整条链路可以在没有模型的环境里跑通。

为什么要有第 2 种:CI 与离线环境装不了 torch。
但绝不允许"悄悄换掉模型然后宣称成功":provider 会写进 ``version``,
collection 名与 ``vector_id`` 都带 version,``/rag/status`` 也会如实报告当前用的是哪一个。
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import threading
import unicodedata
from pathlib import Path
from typing import Any, Optional, Sequence

from app.services.rag.contracts import EmbeddingProvider

logger = logging.getLogger(__name__)

PROVIDER_BGE_M3 = "bge-m3"
PROVIDER_HASH = "hash"

#: 离线降级实现的固定版本号(改了算法必须递增,否则旧向量会被误用)
HASH_PROVIDER_VERSION = "hash-v1"


class EmbeddingError(RuntimeError):
    """Embedding 不可用(缺依赖 / 模型加载失败 / 维数不符)。"""


class _ProviderAliases:
    """任务书 §6.1 用 ``embed_documents/embed_query/dimension/model_id`` 命名。

    这里同时提供两套名字(encode_* / embed_*),这样接入方按哪份契约写都能用,
    底层只有一份实现,不会出现"两套 API 行为不一致"。
    """

    dim: int
    version: str

    # --- 命名别名 --------------------------------------------------------- #
    @property
    def dimension(self) -> int:
        return self.dim

    @property
    def model_id(self) -> str:
        return self.version

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self.encode_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        return self.encode_query(text)

    # --- 校验与探活 ------------------------------------------------------- #
    def validate_vector(self, vector: Sequence[float], expected_dim: Optional[int] = None) -> bool:
        """校验维度、非 NaN、非 Inf(任务书 §6.5)。"""
        dim = int(expected_dim or self.dim)
        if len(vector) != dim:
            raise EmbeddingError(f"向量维数不符:期望 {dim},实际 {len(vector)}")
        for value in vector:
            number = float(value)
            if math.isnan(number) or math.isinf(number):
                raise EmbeddingError("向量包含 NaN/Inf")
        return True

    def health_check(self) -> bool:
        """离线探活:中英各编码一句并核对维数。"""
        try:
            vectors = self.encode_documents(["成都武侯祠", "Chengdu museum"])
        except Exception:  # noqa: BLE001 - 探活失败返回 False,不抛
            return False
        if len(vectors) != 2:
            return False
        return all(len(vector) == self.dim for vector in vectors)


# --------------------------------------------------------------------------- #
# 真实实现:bge-m3
# --------------------------------------------------------------------------- #
class BgeM3EmbeddingProvider(_ProviderAliases):
    """本地 bge-m3(懒加载,进程内单例)。"""

    def __init__(self, model_name: str = "BAAI/bge-m3", batch_size: int = 8) -> None:
        self._model_name = model_name
        self._batch_size = max(1, int(batch_size))
        self._model: Any = None
        self._lock = threading.Lock()
        self.dim = 1024
        self.version = f"bgem3-{_short_hash(model_name)}"

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is not None:
                return self._model

            # 支持"本地权重目录":离线机器可把 bge-m3 权重放在任意可读目录,
            # 用 RAG_EMBEDDING_MODEL=<绝对路径> 指过来,不再联网。
            local_dir = Path(str(self._model_name))
            if local_dir.is_dir():
                os.environ.setdefault("HF_HUB_OFFLINE", "1")
                os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
                load_target = str(local_dir)
            else:
                load_target = str(self._model_name)

            try:
                from FlagEmbedding import BGEM3FlagModel
            except Exception as exc:  # noqa: BLE001 - 缺依赖要给出可操作的错误
                raise EmbeddingError(
                    "bge-m3 不可用:未安装 FlagEmbedding/torch。"
                    "请 pip install -r requirements-rag.txt,"
                    "或显式设置 RAG_EMBEDDING_PROVIDER=hash 使用离线降级(仅供测试)。"
                ) from exc

            try:
                self._model = BGEM3FlagModel(load_target, use_fp16=False)
            except Exception as exc:  # noqa: BLE001 - 下载失败/内存不足
                raise EmbeddingError(
                    f"bge-m3 模型加载失败({load_target}):{type(exc).__name__}: {exc}"
                ) from exc
        return self._model

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self._encode(list(texts))

    def encode_query(self, text: str) -> list[float]:
        vectors = self._encode([text])
        return vectors[0] if vectors else []

    def _encode(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        model = self._ensure_model()
        output = model.encode(
            texts,
            batch_size=self._batch_size,
            max_length=8192,
            return_dense=True,
            return_sparse=False,
            return_colbert_vecs=False,
        )
        dense = output.get("dense_vecs") if isinstance(output, dict) else None
        if dense is None:
            raise EmbeddingError("bge-m3 没有返回 dense 向量")

        vectors: list[list[float]] = []
        for row in dense:
            vector = [float(value) for value in row]
            if len(vector) != self.dim:
                raise EmbeddingError(
                    f"向量维数不符:期望 {self.dim},实际 {len(vector)};"
                    "禁止把不同维数的向量混进同一 collection"
                )
            vectors.append(_l2_normalize(vector))
        return vectors


# --------------------------------------------------------------------------- #
# 离线降级实现(显式声明,仅供测试)
# --------------------------------------------------------------------------- #
class HashEmbeddingProvider(_ProviderAliases):
    """确定性哈希向量:无语义能力,只用于离线跑通链路与单元测试。"""

    def __init__(self, dim: int = 256) -> None:
        self.dim = max(8, int(dim))
        self.version = f"{HASH_PROVIDER_VERSION}-d{self.dim}"

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._encode_one(text) for text in texts]

    def encode_query(self, text: str) -> list[float]:
        return self._encode_one(text)

    def _encode_one(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for token in _tokens(text):
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vector[index] += sign
        return _l2_normalize(vector)


# --------------------------------------------------------------------------- #
# 工厂
# --------------------------------------------------------------------------- #
_cache: dict[str, EmbeddingProvider] = {}
_cache_lock = threading.Lock()


def get_embedding_provider(settings: Any) -> EmbeddingProvider:
    """按配置返回 provider(进程内缓存)。

    未知 provider 直接抛错,绝不静默回退 —— 静默回退会让索引与查询用到不同模型。
    """
    name = str(getattr(settings, "rag_embedding_provider", PROVIDER_BGE_M3) or "").strip().lower()
    model = str(getattr(settings, "rag_embedding_model", "BAAI/bge-m3"))
    batch = int(getattr(settings, "rag_embedding_batch_size", 8) or 8)
    dim = int(getattr(settings, "rag_embedding_dim", 1024) or 1024)

    key = f"{name}:{model}:{batch}:{dim}"
    with _cache_lock:
        if key in _cache:
            return _cache[key]

        if name == PROVIDER_BGE_M3:
            provider: EmbeddingProvider = BgeM3EmbeddingProvider(model, batch)
        elif name == PROVIDER_HASH:
            logger.warning(
                "RAG 使用离线降级 embedding(hash):只适合测试,不具语义能力"
            )
            provider = HashEmbeddingProvider(dim)
        else:
            raise EmbeddingError(
                f"未知的 RAG_EMBEDDING_PROVIDER={name!r};支持 {PROVIDER_BGE_M3} / {PROVIDER_HASH}"
            )

        _cache[key] = provider
        return provider


def reset_embedding_cache() -> None:
    """测试用:清空 provider 缓存。"""
    with _cache_lock:
        _cache.clear()


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _tokens(text: str) -> list[str]:
    """离线实现用的分词:汉字按单字 + 英文按词,足够产生稳定哈希。"""
    normalized = unicodedata.normalize("NFKC", str(text or "")).casefold()
    tokens: list[str] = []
    buffer: list[str] = []
    for char in normalized:
        if "\u4e00" <= char <= "\u9fff":
            if buffer:
                tokens.append("".join(buffer))
                buffer = []
            tokens.append(char)
        elif char.isalnum():
            buffer.append(char)
        else:
            if buffer:
                tokens.append("".join(buffer))
                buffer = []
    if buffer:
        tokens.append("".join(buffer))
    return tokens or ["<empty>"]


def _l2_normalize(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return [0.0 for _ in vector]
    return [float(value) / norm for value in vector]


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


__all__ = [
    "BgeM3EmbeddingProvider",
    "EmbeddingError",
    "HashEmbeddingProvider",
    "PROVIDER_BGE_M3",
    "PROVIDER_HASH",
    "get_embedding_provider",
    "reset_embedding_cache",
]
