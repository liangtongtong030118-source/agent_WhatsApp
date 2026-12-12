"""外贸 WhatsApp 智能客服核心模块。

- config_manager: 配置文件读写（支持网页热更新）
- kb_engine: 文档解析、切片、ChromaDB 增删查
- llm_client: 兼容 OpenAI SDK 的国内大模型封装
- db_logger: SQLite 询盘与转人工日志
- chatwoot_api: Chatwoot REST API 封装
"""

__version__ = "1.0.0"
