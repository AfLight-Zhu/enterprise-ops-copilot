"""pytest 公共夹具：小型合成数仓 + 隔离状态目录的离线配置。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ops_copilot.config import Settings, load_settings  # noqa: E402
from ops_copilot.warehouse.generator import generate_warehouse  # noqa: E402

POLICY_DIR = ROOT / "data" / "policy"


@pytest.fixture(scope="session")
def warehouse_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """会话级只读数仓：5000 订单 / 300 工单（生成 <0.2s），供服务与评测测试复用。"""
    out = tmp_path_factory.mktemp("warehouse")
    generate_warehouse(out, rows=5000, tickets=300, seed=42, force=True)
    return out


def make_settings(tmp_path: Path, warehouse_dir: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "warehouse_dir": str(warehouse_dir),
        "state_dir": str(tmp_path / "state"),
        "policy_dir": str(POLICY_DIR),
        "reports_dir": str(tmp_path / "reports"),
        "llm_provider": "offline",
        "auto_init_warehouse": True,
    }
    base.update(overrides)
    return load_settings(**base)


@pytest.fixture
def settings(tmp_path: Path, warehouse_dir: Path) -> Settings:
    return make_settings(tmp_path, warehouse_dir)


@pytest.fixture
def service(settings: Settings):
    from ops_copilot.graph import CopilotService

    svc = CopilotService(settings)
    try:
        yield svc
    finally:
        svc.close()
