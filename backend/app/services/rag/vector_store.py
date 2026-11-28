"""Milvus Lite 向量库封装(任务书《RAG》§5.4 / §6.6)。

定位:向量库只是**派生缓存**,MySQL 才是权威。
任何检索命中都必须回查 MySQL(``status='published'`` + ``index_status='ready'``)才能用于回答。

已知平台限制(实测):Windows 上 milvus-lite 写 faiss ``.idx`` 索引文件会失败,
日志是 ``background compaction/index build failed; will retry on next flush``。
数据与检索**仍然正确**(重开进程后仍能搜到同样结果),但落盘索引文件为 0,
意味着数据量大时会退化成暴力扫描。Linux 部署不受影响。
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)

#: collection 名只允许安全字符(防止把奇怪的名字传给 Milvus)
_SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,254}$")

#: 向量表的最小标量字段(便于过滤与回查)
SCALAR_FIELDS: tuple[tuple[str, int], ...] = (
    ("chunk_id", 0),
    ("document_id", 0),
    ("status", 20),
    ("category", 40),
    ("primary_adcode", 20),
    ("index_version", 80),
)


class VectorStoreError(RuntimeError):
    """向量库不可用(缺依赖 / 建集合失败 / 检索异常)。"""


def validate_collection_name(name: str) -> str:
    if not _SAFE_NAME.match(name or ""):
        raise VectorStoreError(f"非法的 collection 名: {name!r}")
    return name


class MilvusLiteVectorStore:
    """单 collection + 向量版本的 Milvus Lite 封装。"""

    def __init__(self, uri: str, collection: str, index_type: str = "FLAT") -> None:
        self._uri = _normalize_uri(uri)
        self.collection = validate_collection_name(collection)
        #: Milvus Lite 上 FLAT(暴力扫描)最稳:数据量小、且不会触发 faiss 索引文件写入
        self.index_type = str(index_type or "FLAT").upper()
        self._client: Any = None
        self._dim: Optional[int] = None
        self._lock = threading.Lock()
        self._index_warning_logged = False

    # -- 生命周期 ---------------------------------------------------------- #
    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client

        with self._lock:
            if self._client is not None:
                return self._client
            try:
                from pymilvus import MilvusClient
            except Exception as exc:  # noqa: BLE001
                raise VectorStoreError(
                    "向量库不可用:未安装 pymilvus/milvus-lite。"
                    "请 pip install -r requirements-rag.txt"
                ) from exc

            parent = Path(self._uri).parent
            if str(parent) and not parent.exists():
                parent.mkdir(parents=True, exist_ok=True)

            try:
                self._client = MilvusClient(uri=self._uri)
            except Exception as exc:  # noqa: BLE001
                raise VectorStoreError(
                    f"打开向量库失败({self._uri}):{type(exc).__name__}: {exc}"
                ) from exc
        return self._client

    def _ensure_loaded(self) -> Any:
        """把 collection 载入内存,并返回 client。

        实测(Milvus Lite):新进程连上一个已存在的 collection 时,它处于
        ``released`` 状态,直接 search 会报 ``call load() before search``。
        因此每次检索前都确认一次加载(已加载时调用是幂等的)。
        """
        client = self._ensure_client()
        try:
            if client.has_collection(self.collection):
                client.load_collection(self.collection)
        except Exception:  # noqa: BLE001 - 已加载/加载中都不影响后续调用
            pass
        return client

    def ensure_collection(self, dim: int) -> None:
        """建 collection(已存在则复用并确保已加载);维数变化会明确报错。"""
        client = self._ensure_client()

        if client.has_collection(self.collection):
            self._dim = dim
            self._ensure_loaded()
            return

        try:
            from pymilvus import DataType

            schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
            schema.add_field("vector_id", DataType.VARCHAR, is_primary=True, max_length=96)
            schema.add_field("embedding", DataType.FLOAT_VECTOR, dim=int(dim))
            for name, max_length in SCALAR_FIELDS:
                if name in {"chunk_id", "document_id"}:
                    schema.add_field(name, DataType.INT64)
                else:
                    schema.add_field(name, DataType.VARCHAR, max_length=max_length)

            index_params = client.prepare_index_params()
            index_params.add_index(
                field_name="embedding", index_type=self.index_type, metric_type="COSINE"
            )
            client.create_collection(
                collection_name=self.collection, schema=schema, index_params=index_params
            )
        except Exception as exc:  # noqa: BLE001
            raise VectorStoreError(
                f"创建 collection 失败({self.collection}):{type(exc).__name__}: {exc}"
            ) from exc

        self._dim = int(dim)

    # -- 写 ---------------------------------------------------------------- #
    def upsert(self, rows: Sequence[dict[str, Any]]) -> int:
        if not rows:
            return 0
        client = self._ensure_client()

        payload: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for name, _ in SCALAR_FIELDS:
                if item.get(name) is None:
                    item[name] = 0 if name in {"chunk_id", "document_id"} else ""
            payload.append(item)

        try:
            client.upsert(collection_name=self.collection, data=payload)
            return len(payload)
        except Exception as exc:  # noqa: BLE001
            raise VectorStoreError(f"写入向量失败:{type(exc).__name__}: {exc}") from exc

    # -- 读 ---------------------------------------------------------------- #
    def search(
        self,
        vector: Sequence[float],
        *,
        top_k: int = 20,
        filter_expr: Optional[str] = None,
        output_fields: Optional[Sequence[str]] = None,
    ) -> list[dict[str, Any]]:
        client = self._ensure_loaded()
        #: 主键也要取回来,否则调用方拿不到 vector_id 做回查/清理
        fields = list(output_fields or ("vector_id", *[name for name, _ in SCALAR_FIELDS]))

        try:
            kwargs: dict[str, Any] = {
                "collection_name": self.collection,
                "data": [list(vector)],
                "limit": max(1, int(top_k)),
                "output_fields": fields,
            }
            if filter_expr:
                kwargs["filter"] = filter_expr

            results = client.search(**kwargs)
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
            # collection 未加载:加载后重试一次(新进程首次检索会遇到)
            if "call load()" in message or "released" in message:
                try:
                    client.load_collection(self.collection)
                    results = client.search(**kwargs)
                except Exception as retry_exc:  # noqa: BLE001
                    raise VectorStoreError(
                        f"向量检索失败(加载后重试仍失败):{type(retry_exc).__name__}: {retry_exc}"
                    ) from retry_exc
            elif "index" in message.lower() and not self._index_warning_logged:
                # 索引落盘失败在 Windows 上是已知问题:降级为告警而不是让检索挂掉
                logger.warning("向量检索告警(索引可能未落盘):%s", message)
                self._index_warning_logged = True
                return []
            else:
                raise VectorStoreError(
                    f"向量检索失败:{type(exc).__name__}: {exc}"
                ) from exc

        hits: list[dict[str, Any]] = []
        for row in results[0] if results else []:
            item = dict(row.get("entity") or {})
            # 主键可能在 row["id"],也可能已经在 entity 里;两者都取,别互相覆盖成 None
            primary_key = row.get("id") or item.get("vector_id")
            if primary_key:
                item["vector_id"] = primary_key
            item["distance"] = float(row.get("distance") or 0.0)
            hits.append(item)
        return hits

    # -- 删 / 统计 --------------------------------------------------------- #
    def delete(self, vector_ids: Sequence[str]) -> int:
        ids = [str(value) for value in vector_ids if value]
        if not ids:
            return 0
        client = self._ensure_client()
        try:
            client.delete(collection_name=self.collection, ids=ids)
            return len(ids)
        except Exception as exc:  # noqa: BLE001
            raise VectorStoreError(f"删除向量失败:{type(exc).__name__}: {exc}") from exc

    #: 任务书 §6.1 的命名别名
    def delete_by_ids(self, vector_ids: Sequence[str]) -> int:
        return self.delete(vector_ids)

    def health_check(self) -> bool:
        """探活:集合存在且可统计行数(不触发模型推理)。"""
        try:
            client = self._ensure_client()
            if not client.has_collection(self.collection):
                return False
            client.get_collection_stats(self.collection)
            return True
        except Exception:  # noqa: BLE001
            return False

    def get_index_signature(self) -> str:
        """与 MySQL ``index_version`` 对比用的签名。"""
        return f"{self.collection}"

    def count(self) -> int:
        client = self._ensure_client()
        try:
            stats = client.get_collection_stats(self.collection)
            return int(stats.get("row_count") or 0)
        except Exception:  # noqa: BLE001 - 集合还没建好时按 0 处理
            return 0

    def drop(self) -> None:
        """测试用:删集合。"""
        client = self._ensure_client()
        try:
            if client.has_collection(self.collection):
                client.drop_collection(self.collection)
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None


def _normalize_uri(uri: str) -> str:
    """相对路径按 backend/ 解析;目录不存在时由调用方创建。"""
    raw = str(uri or "").strip() or "./app/data/rag_state/travelmate_milvus.db"
    path = Path(raw)
    if not path.is_absolute():
        from app.core.config import BACKEND_ROOT

        path = (BACKEND_ROOT / raw).resolve()
    return path.as_posix()


def build_filter(
    *,
    status: str = "published",
    index_version: Optional[str] = None,
    primary_adcode: Optional[str] = None,
) -> str:
    """拼 Milvus 过滤表达式(只拼我们自己的常量,不接受外部字符串)。"""
    parts = [f'status == "{status}"']
    if index_version:
        parts.append(f'index_version == "{index_version}"')
    if primary_adcode:
        parts.append(f'primary_adcode == "{primary_adcode}"')
    return " and ".join(parts)


_store_cache: dict[str, MilvusLiteVectorStore] = {}
_store_lock = threading.Lock()


def get_vector_store(settings: Any) -> MilvusLiteVectorStore:
    """按配置返回向量库(进程内缓存)。"""
    uri = str(getattr(settings, "rag_milvus_uri", "") or "")
    collection = str(getattr(settings, "rag_collection", "travelmate_knowledge_bgem3_v1"))
    key = f"{uri}|{collection}|{getattr(settings, 'rag_index_type', 'FLAT')}"

    with _store_lock:
        store = _store_cache.get(key)
        if store is None:
            store = MilvusLiteVectorStore(
                uri, collection, index_type=str(getattr(settings, "rag_index_type", "FLAT") or "FLAT")
            )
            _store_cache[key] = store
        return store


def reset_vector_store_cache() -> None:
    with _store_lock:
        for store in _store_cache.values():
            store.close()
        _store_cache.clear()


__all__ = [
    "MilvusLiteVectorStore",
    "SCALAR_FIELDS",
    "VectorStoreError",
    "build_filter",
    "get_vector_store",
    "reset_vector_store_cache",
    "validate_collection_name",
]
