# 贡献指南

感谢关注本项目。仓库定位是「可本地复现的企业级 AI 应用参考实现」，欢迎提 Issue / PR。

## 开发约定

1. Python 3.10+；依赖安装：`pip install -r requirements.txt`（或 `pip install -e ".[dev]"`）。
2. 所有 LLM 调用必须通过 `ops_copilot.llm.base.LLMClient` 接口，测试默认走 `offline` 模式，**禁止在测试中访问网络**。
3. 新增节点 / 工具必须接入 Harness 运行时（预算检查、Trace span、超时与异常处理），不得绕过。
4. SQL 一律经过 `ops_copilot.sql.guard.SqlGuard`（单条 SELECT、表白名单、列白名单、禁用函数、RLS、LIMIT）。
5. 新增语义指标/维度只改 `src/ops_copilot/semantic/definitions.json`，不要在节点里硬编码 SQL。
6. 提交前本地检查：

```bash
ruff check src tests examples scripts
python -m pytest -q
python -m ops_copilot.cli eval --suite golden
```

## 提交信息

使用语义化前缀：`feat:` / `fix:` / `test:` / `docs:` / `chore:` / `ci:` / `refactor:`。一次提交只做一件事。

## 数据与合规

- 仓库内所有业务数据均为**确定性合成数据**（`scripts/generate_warehouse.py`），不包含任何真实用户、订单或企业信息。
- 真实模型密钥只通过环境变量注入；`.env`、`data/state/`、`data/warehouse/` 已在 `.gitignore` 中。
- 评测基线（`evals/baseline.json`）更新时必须在提交说明中附上运行命令与数据集规模。
