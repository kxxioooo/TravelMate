"""应用配置:集中读取环境变量,并构造数据库连接串。

其它模块一律通过 get_settings() 读取配置,不直接读 os.environ,
这样将来增加 DEEPSEEK_API_KEY / AMAP_API_KEY 时只需要改这一处。
"""

from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: 这些占位符等价于"没填 Key",避免把模板值当成真 Key 去发请求
_PLACEHOLDER_KEYS = {"", "change_me", "your_api_key", "replace_me", "none", "null"}


def _usable_key(value: object) -> bool:
    """判断一个 Key 是否真的可用(空 / 占位符 / 纯空白都不算)。"""
    return str(value or "").strip().lower() not in _PLACEHOLDER_KEYS

# app/core/config.py -> backend/app/core/config.py
BACKEND_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_ROOT.parent


class Settings(BaseSettings):
    """v0.1 全部可配置项。字段名与环境变量名大小写无关。"""

    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000

    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str = "travelmate"
    mysql_password: str = "change_me"
    mysql_database: str = "travelmate"

    jwt_secret: str = "change_me"
    jwt_expire_minutes: int = 1440

    frontend_origin: str = "http://localhost:5173"

    # v0.2 第三方服务:高德(天气 / POI)+ DeepSeek(美食名单 → v0.3 起是通用 Chat / Tool Calling)
    # 默认值一律是占位符:缺失或仍是 change_me 时业务层给出可控错误,绝不带着假 Key 发请求。
    amap_api_key: str = "change_me"
    deepseek_api_key: str = "change_me"
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"

    # 导航与路线规划(任务书《高德地图导航与路线规划》):默认开启,
    # 但真正的门禁是 AMAP_API_KEY —— 没有有效 Key 时业务层返回 NAVIGATION_DISABLED。
    # 前端地图另需单独的 Web JSAPI Key(VITE_AMAP_JS_KEY),与这里的 Web 服务 Key 不同。
    amap_navigation_enabled: bool = True

    # v0.3 Agent:工具循环上限(防止模型无限调工具)+ 单次请求注入的历史消息条数上限。
    # 数据库仍然保存全部消息,这两个值只影响单次请求的 token 成本(§17.5 / §33)。
    agent_max_tool_rounds: int = 5
    agent_context_message_limit: int = 30

    # v0.3.1 i18n:翻译缓存与批量结构化翻译的成本 / 稳定性闸门(§6.3 / §13.2)。
    # - translation_cache_enabled:关掉后不读也不写 entity_translations(仍然会翻译);
    # - translation_batch_size:单次 DeepSeek 请求最多带多少条待翻译字段(契约要求 ≤ 该值);
    # - translation_timeout_seconds:单次翻译请求超时,超时按失败降级,不阻塞整页;
    # - translation_max_retries:失败后的有限重试次数(0 = 不重试)。
    translation_cache_enabled: bool = True
    translation_batch_size: int = 10
    translation_timeout_seconds: float = 20.0
    translation_max_retries: int = 1

    # 任务书 §3.1:单个会话最多绑定多少个城市标签(0/1/多都合法,只是有上限)。
    conversation_city_max_count: int = 20

    # 任务书 §4 / §5:记忆与跨会话检索的授权、预算与开关。
    # 默认全部关闭 —— 用户主动授权后才会把历史/画像注入模型上下文。
    memory_feature_enabled: bool = True
    memory_history_default_enabled: bool = False
    memory_profile_learning_default_enabled: bool = False
    memory_history_lookback_days: int = 180
    memory_history_candidate_limit: int = 500
    memory_history_top_k: int = 5
    memory_history_per_conversation_limit: int = 2
    memory_history_excerpt_max_chars: int = 300
    memory_profile_max_chars: int = 600
    memory_context_max_chars: int = 2500
    memory_model_input_token_budget: int = 8000

    # 任务书 §7 / 《RAG》§12.1:知识增强的总开关与各路径开关。
    # 默认全关:索引与 API 就绪后再逐级开启;关闭时必须无缝退回原有聊天。
    rag_enabled: bool = False
    rag_local_enabled: bool = True
    rag_web_enabled: bool = False
    rag_memory_enabled: bool = True

    # Embedding:默认真实的 bge-m3;只有显式设 RAG_EMBEDDING_PROVIDER=hash
    # 才走离线降级实现(供离线测试/CI,**不是**生产默认)。
    rag_embedding_provider: str = "bge-m3"
    rag_embedding_model: str = "BAAI/bge-m3"
    rag_embedding_dim: int = 1024
    rag_embedding_batch_size: int = 8

    # 向量库(Milvus Lite 本地持久化;部署时可切 Standalone 的 URI)
    rag_vector_backend: str = "milvus-lite"
    rag_milvus_uri: str = "./app/data/rag_state/travelmate_milvus.db"
    rag_collection: str = "travelmate_knowledge_bgem3_v1"
    #: 向量索引类型。Milvus Lite + 小数据量用 FLAT 最稳(不写 faiss 索引文件);
    #: 大数据量/Standalone 可改 AUTOINDEX。
    rag_index_type: str = "FLAT"

    # 切分与检索参数
    rag_chunk_size: int = 700
    rag_chunk_overlap: int = 120
    rag_dense_top_k: int = 20
    rag_bm25_top_k: int = 20
    rag_final_top_k: int = 6
    rag_max_evidence_chars: int = 6000
    rag_retrieval_timeout_seconds: float = 12.0
    rag_max_tool_searches_per_turn: int = 1

    # 联网检索(没有有效 Provider/Key 时明确禁用,绝不谎称联网已发生)
    web_search_provider: str = "none"
    tavily_api_key: str = ""
    web_search_timeout_seconds: float = 8.0
    web_search_max_results: int = 5
    web_page_max_bytes: int = 1_048_576
    web_cache_ttl_seconds: int = 3600

    # ---------- 任务书《AI Agent 文档生成》§12 ----------
    #: 总开关。false 时不注册文档工具,聊天与 RAG 照常。
    document_export_enabled: bool = True
    #: 私有存储根目录(相对 backend/ 或绝对路径);**不得**放在前端静态目录下
    doc_storage_root: str = "./app/data/generated_documents"
    #: 单个行程最多几天 / 最多几个城市
    doc_max_days: int = 30
    doc_max_cities: int = 20
    #: 生成文件大小上限(字节)
    doc_max_file_bytes: int = 10 * 1024 * 1024
    #: 下载有效期(小时)
    doc_ttl_hours: int = 168
    #: 同一轮最多生成几份文档 / 单用户每天上限
    doc_max_per_turn: int = 2
    doc_max_per_user_per_day: int = 20
    #: 单次生成的整体超时(秒):超时按失败处理,不允许挂死请求
    doc_generation_timeout_seconds: float = 150.0
    #: 行程 JSON 草稿生成超时(秒)
    doc_draft_timeout_seconds: float = 90.0
    #: PPT 最大幻灯片数(超出则拒绝或压缩)
    doc_max_slides: int = 40

    # ---------- 多智能体辩论(第三方交付件 MULTI_AGENT_DEBATE)----------
    #: 总开关。默认关闭:开启后每轮聊天最多**新增 9 次**模型请求(见 docs)。
    #: 只有 DeepSeek 一家无法形成辩论:必须再配至少一家(豆包 / Qwen)。
    multi_agent_debate_enabled: bool = False
    doubao_api_key: str = ""
    doubao_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    #: 火山方舟的 Endpoint ID(不是模型名)
    doubao_model: str = ""
    qwen_api_key: str = ""
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    qwen_model: str = "qwen-plus"
    #: 互评轮数(代码里限制 1~3)
    multi_agent_debate_rounds: int = 1
    multi_agent_timeout_seconds: float = 45.0

    @model_validator(mode="after")
    def _validate_documents(self) -> "Settings":
        if self.doc_max_days <= 0 or self.doc_max_days > 60:
            raise ValueError("DOC_MAX_DAYS 必须在 1~60 之间")
        if self.doc_max_file_bytes <= 0:
            raise ValueError("DOC_MAX_FILE_BYTES 必须大于 0")
        if self.doc_ttl_hours <= 0:
            raise ValueError("DOC_TTL_HOURS 必须大于 0")
        if self.doc_max_per_turn <= 0:
            raise ValueError("DOC_MAX_PER_TURN 必须大于 0")
        return self

    @model_validator(mode="after")
    def _validate_multi_agent(self) -> "Settings":
        """辩论轮数/超时必须在安全范围内(代码里还会再夹一次)。"""
        if not 1 <= int(self.multi_agent_debate_rounds) <= 3:
            raise ValueError("MULTI_AGENT_DEBATE_ROUNDS 必须在 1~3 之间")
        if self.multi_agent_timeout_seconds <= 0:
            raise ValueError("MULTI_AGENT_TIMEOUT_SECONDS 必须大于 0")
        return self

    @property
    def multi_agent_providers(self) -> list[str]:
        """当前**真正可用**的辩论参与方(不含 DeepSeek,它始终可用)。

        只有至少一家可用时辩论才有意义;否则代码会原样返回 Agent 回答。
        """
        providers: list[str] = []
        if _usable_key(self.doubao_api_key) and self.doubao_model.strip():
            providers.append("doubao")
        if _usable_key(self.qwen_api_key) and self.qwen_model.strip():
            providers.append("qwen")
        return providers

    @model_validator(mode="after")
    def _validate_rag(self) -> "Settings":
        """启动即校验:参数矛盾时直接失败,而不是运行到一半才发现。"""
        if self.rag_chunk_size <= 0:
            raise ValueError("RAG_CHUNK_SIZE 必须大于 0")
        if self.rag_chunk_overlap < 0:
            raise ValueError("RAG_CHUNK_OVERLAP 不能为负")
        if self.rag_chunk_overlap >= self.rag_chunk_size:
            raise ValueError("RAG_CHUNK_OVERLAP 必须小于 RAG_CHUNK_SIZE")
        for name in ("rag_dense_top_k", "rag_bm25_top_k", "rag_final_top_k"):
            if int(getattr(self, name)) <= 0:
                raise ValueError(f"{name.upper()} 必须大于 0")
        if self.rag_embedding_dim <= 0:
            raise ValueError("RAG_EMBEDDING_DIM 必须大于 0")
        return self


@lru_cache
def get_settings() -> Settings:
    """加载并缓存环境变量,整个进程只解析一次 .env。"""
    return Settings()


def build_database_url(settings: Settings) -> str:
    """构造 SQLAlchemy 使用的 mysql+pymysql 连接串(密码做 URL 编码)。"""
    return (
        f"mysql+pymysql://{settings.mysql_user}:{quote_plus(settings.mysql_password)}"
        f"@{settings.mysql_host}:{settings.mysql_port}/{settings.mysql_database}"
        f"?charset=utf8mb4"
    )
