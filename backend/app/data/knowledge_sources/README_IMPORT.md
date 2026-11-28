# TravelMate RAG：10 篇景点知识库样本

此文件夹包含 10 篇根据公开百科条目重新撰写的简要景点知识卡片（不含图像），以及符合 RAG 开发 README 示例字段的 manifest.json。

**注意：这不是百科全文镜像，也不意味着事实已由景区主管部门核验。所有条目 approved=false，请先审阅来源、许可和内容后再更改。**

## 文件安装

把 knowledge_sources 下的 10 个 .md 和 manifest.json 复制到 TravelMate/backend/app/data/knowledge_sources/。

确认已经由 Codex 实现 `backend/scripts/rag_ingest.py` 和相关 indexing/embedding/Milvus 模块。若当前仓库无这些文件，先运行 Codex 完成 RAG README，不要把复制文件误认为成功入库。

1. 人工审核每篇 md 和原始网页；核对许可要求及事实。
2. 将获准发布的 manifest 文档项 `approved` 修改为 `true`，未经审核继续 `false`。
3. 根据 Codex 的 CLI 参数，先在项目根目录运行：

```powershell
python backend/scripts/rag_ingest.py --manifest backend/app/data/knowledge_sources/manifest.json --dry-run
```

4. 无报错后移除 --dry-run 执行真正导入；再用如下命令做查询：

```powershell
python backend/scripts/rag_ingest.py --manifest backend/app/data/knowledge_sources/manifest.json
python backend/scripts/rag_smoke_test.py --query "成都武侯祠历史"
```

5. 通过 smoke test 后启用 `RAG_ENABLED=true`，并用实际聊天测试来源引用。

**这些命令来自待开发的 RAG README 接口约定，不保证尚未实现的仓库可直接运行。**

## 许可与来源

- 原始来源见 manifest.json / 每篇 md。
- Wikipedia/Wikimedia 文本通常遵循 CC BY-SA 4.0；需要署名、原文及许可链接、改写标记；对衍生文本的再分发需遵循适用 ShareAlike 条款。
- 静态文化资料不能用于声称实时票价、交通、营业时间、天气。
- 若正式产品需更高权威性，应逐项用景区官网、文旅主管部门和可信资料交叉核验。
