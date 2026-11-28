"""文档生成服务包(任务书《AI Agent 文档生成》)。

分层(与任务书 §4 对应):

- ``contracts``:状态/错误码/安全文件名/渲染与存储 Protocol;
- ``template_registry``:模板白名单与样式;
- ``storage``:私有目录、临时文件、原子落盘、SHA256、格式校验;
- ``word_renderer`` / ``ppt_renderer``:只接收已校验的 ``ItineraryDraft``;
- ``itinerary_extractor`` / ``itinerary_builder``:需求 → 结构化草稿;
- ``facts_adapter``:复用已有 RAG/高德/画像,补齐真实来源;
- ``repository``:Job / Artifact 的 MySQL 状态机与 owner 校验;
- ``generation_service``:唯一业务总编排;
- ``download_service`` / ``cleanup_service``:受控下载与过期清理。

红线:不执行模型生成的代码,不依赖 Office/WPS,不把磁盘路径交给前端。
"""
