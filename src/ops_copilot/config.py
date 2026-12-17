"""集中配置：pydantic-settings 读取 ``OPS_*`` 环境变量与项目根目录 ``.env``，启动即校验。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = Path(__file__).resolve().parent

LLMProvider = Literal["offline", "deepseek", "openai_compat"]


class Settings(BaseSettings):
    """全局配置。默认全部离线可运行；真实模型通过环境变量开启。"""

    model_config = SettingsConfigDict(
        env_prefix="OPS_",
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "enterprise-ops-copilot"

    # ── 路径 ────────────────────────────────────────────────
    warehouse_dir: Path = Field(default_factory=lambda: PROJECT_ROOT / "data" / "warehouse")
    policy_dir: Path = Field(default_factory=lambda: PROJECT_ROOT / "data" / "policy")
    state_dir: Path = Field(default_factory=lambda: PROJECT_ROOT / "data" / "state")
    reports_dir: Path = Field(default_factory=lambda: PROJECT_ROOT / "reports")
    eval_baseline_path: Path = Field(default_factory=lambda: PROJECT_ROOT / "evals" / "baseline.json")
    eval_golden_path: Path = Field(default_factory=lambda: PROJECT_ROOT / "evals" / "golden.json")

    # ── 数仓 ────────────────────────────────────────────────
    auto_init_warehouse: bool = True
    demo_warehouse_rows: int = Field(default=50_000, ge=100)
    demo_warehouse_tickets: int = Field(default=2_000, ge=10)
    warehouse_lock_rows: int = 0  # 0 表示不限制
    duckdb_threads: int = Field(default=4, ge=1, le=64)
    duckdb_memory_limit: str = "2GB"

    # ── LLM（DeepSeek 为 OpenAI 兼容接口）────────────────────
    llm_provider: LLMProvider = "offline"
    llm_model: str = "deepseek-chat"
    llm_base_url: str = "https://api.deepseek.com"
    llm_api_key: str = ""
    llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    llm_timeout_seconds: float = Field(default=45.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)

    # 示例单价（元 / 百万 token，仅用于预算估算，可按企业合同价覆盖）
    price_input_per_m_cny: float = Field(default=2.0, ge=0)
    price_output_per_m_cny: float = Field(default=8.0, ge=0)

    # ── Harness 运行预算 ─────────────────────────────────────
    max_steps: int = Field(default=16, ge=1, le=60)
    max_tool_calls: int = Field(default=10, ge=1, le=60)
    max_tokens_per_run: int = Field(default=12_000, ge=100)
    max_cost_per_run_cny: float = Field(default=0.5, gt=0)
    run_timeout_seconds: float = Field(default=60.0, gt=0)
    max_revisions: int = Field(default=1, ge=0, le=3)

    tool_retry_attempts: int = Field(default=2, ge=0, le=5)
    tool_retry_backoff_seconds: float = Field(default=0.05, ge=0)
    tool_timeout_seconds: float = Field(default=20.0, gt=0)
    circuit_breaker_failures: int = Field(default=3, ge=1)
    circuit_breaker_cooldown_seconds: float = Field(default=30.0, gt=0)

    # ── SQL 安全 ─────────────────────────────────────────────
    max_sql_rows: int = Field(default=200, ge=1, le=10_000)
    sql_timeout_seconds: float = Field(default=15.0, gt=0)

    # ── 语义缓存 ─────────────────────────────────────────────
    cache_enabled: bool = True
    cache_similarity_threshold: float = Field(default=0.97, ge=0.0, le=1.0)
    cache_ttl_seconds: int = Field(default=3600, ge=0)
    cache_max_entries: int = Field(default=256, ge=1)

    # ── 动作审批（人民币元）──────────────────────────────────
    action_high_risk_cny: float = Field(default=200.0, gt=0)
    action_max_cny: float = Field(default=500.0, gt=0)

    # ── 检索 ────────────────────────────────────────────────
    retrieval_top_k: int = Field(default=4, ge=1, le=20)
    dense_dim: int = Field(default=512, ge=64, le=4096)

    @model_validator(mode="after")
    def _validate(self) -> Settings:
        if self.llm_provider in ("deepseek", "openai_compat"):
            if not self.llm_api_key or self.llm_api_key.startswith("sk-REPLACE"):
                raise ValueError("llm_api_key 不能为空或占位值：请设置 OPS_LLM_API_KEY")
        if not self.llm_base_url.startswith(("http://", "https://")):
            raise ValueError("llm_base_url 必须以 http:// 或 https:// 开头")
        if self.action_high_risk_cny > self.action_max_cny:
            raise ValueError("action_high_risk_cny 不能大于 action_max_cny")
        if self.demo_warehouse_tickets > 10**9:
            raise ValueError("demo_warehouse_tickets 过大")
        return self

    def model_post_init(self, __context: Any) -> None:
        # 相对路径统一相对项目根目录解析，避免换工作目录后找不到数仓 / 状态文件
        for name in (
            "warehouse_dir",
            "policy_dir",
            "state_dir",
            "reports_dir",
            "eval_baseline_path",
            "eval_golden_path",
        ):
            value: Path = getattr(self, name)
            if not value.is_absolute():
                setattr(self, name, (PROJECT_ROOT / value).resolve())

    # 派生路径
    @property
    def checkpoint_db(self) -> Path:
        return self.state_dir / "checkpoints.sqlite"

    @property
    def action_db(self) -> Path:
        return self.state_dir / "actions.sqlite"

    @property
    def cache_db(self) -> Path:
        return self.state_dir / "semantic_cache.sqlite"

    @property
    def trace_dir(self) -> Path:
        return self.state_dir / "runs"

    @property
    def llm_enabled(self) -> bool:
        return self.llm_provider != "offline"

    def ensure_dirs(self) -> None:
        for path in (self.warehouse_dir, self.state_dir, self.trace_dir, self.reports_dir):
            path.mkdir(parents=True, exist_ok=True)


def load_settings(**overrides: Any) -> Settings:
    """构造配置并将 pydantic 校验错误转换为带 code 的 ConfigError（fail fast）。"""
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        parts = []
        for err in exc.errors():
            loc = ".".join(str(x) for x in err.get("loc", ()))
            parts.append(f"{loc}: {err.get('msg')}")
        raise ConfigError("配置校验失败：" + "；".join(parts)) from exc
