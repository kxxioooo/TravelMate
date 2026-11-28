"""RAG 知识增强服务包(任务书《RAG》)。

模块划分:
- ``contracts``:对外 DTO / Protocol(不依赖具体实现);
- ``embedding_provider``:文本向量化(bge-m3 真实实现 + 显式离线降级);
- ``vector_store``:Milvus Lite 封装(只存可重建向量);
- ``document_loader`` / ``document_cleaner`` / ``chunking_service``:入库前三步;
- ``knowledge_repository``:MySQL 侧的权威读写;
- ``indexing_service``:入库编排(状态机 + 补偿);
- ``query_analyzer`` / ``lexical_index`` / ``local_retriever`` / ``ranking_service``:检索;
- ``web_search_provider`` / ``web_content_service`` / ``web_retriever``:按需联网;
- ``memory_adapter`` / ``realtime_facts_adapter``:只适配、不重写既有模块;
- ``evidence_service`` / ``retrieval_service`` / ``rag_context_service``:编排与上下文。
"""
