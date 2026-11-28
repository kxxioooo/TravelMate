"""记忆与跨会话检索的服务层(任务书 §4 / §5)。

子模块职责:
- ``repository``:所有对 memory_* / user_profiles / messages 的读写与 **owner 校验**;
- ``retrieval``:跨会话历史的候选查询、分词、BM25 排序、提取式证据;
- ``extraction``:从用户消息里做高精度规则抽取(默认 pending);
- ``profile``:显式偏好 + 已确认条目 → 画像合并/重建;
- ``service``:业务编排(授权、删除传播、事务边界);
- ``context``:ContextBundle(喂给模型的结构化上下文)。
"""
