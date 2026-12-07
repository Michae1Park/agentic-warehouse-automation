import os
from pathlib import Path

import yaml
from pydantic_settings import BaseSettings, InitSettingsSource

BASE_TUNABLES = Path(__file__).resolve().parent.parent / "tunables.yaml"
TUNABLES_PATH = Path(os.environ.get("TUNABLES_PATH", BASE_TUNABLES))


def _flat(path: Path) -> dict:
    groups = yaml.safe_load(path.read_text()) or {}
    return {key: value for group in groups.values() for key, value in group.items()}


def load_tunables(path: Path = TUNABLES_PATH) -> dict:
    base = _flat(BASE_TUNABLES)
    variant = _flat(path) if path.resolve() != BASE_TUNABLES else {}
    unknown = set(variant) - set(base)
    if unknown:
        raise ValueError(f"{path} sets unknown tunables: {sorted(unknown)}")
    return {**base, **variant}


class Settings(BaseSettings):
    # Infrastructure: documented in .env.example, set per machine through the environment.
    database_url: str = "postgresql://warehouse:warehouse@localhost:5432/warehouse"
    cors_origins: list[str] = ["http://localhost:5173"]
    llm_base_url: str = "http://localhost:8001/v1"
    robot_ids: list[str] = ["amr-01"]
    seed_sql_path: str = "/srv/db/02_seed.sql"
    robot_backend: str = "mock"
    isaac_url: str = "http://localhost:8020"
    gpu_cost_per_hour: float = 1.0
    otel_endpoint: str = ""

    # Runtime state, set by the simulator reset; not configuration.
    sim_time_scale: float = 1.0
    sim_scenario: str = "default"
    sim_seed: int = 0
    sim_robot_paused: bool = False

    # Experiment parameters: loaded from tunables.yaml.
    agent_max_iterations: int
    stall_tool_calls: int
    agent_token_budget: int
    agent_time_budget_s: float
    agent_temperature: float
    harness_plan: bool
    harness_reanchor: bool
    harness_checks: bool
    harness_replan: bool
    harness_auto_close: bool
    harness_repeat_guard: bool
    llm_model: str
    llm_thinking: bool
    llm_thinking_budget: int | None
    llm_context_tokens: int
    compaction_threshold: float
    compaction_tokens: int | None
    agent_allowed_tiers: set[str]
    agent_approval_tiers: set[str]
    approval_timeout_s: float
    injection_defense: bool
    pick_max_attempts: int
    nav_max_attempts: int
    tote_return_attempts: int
    recovery_enabled: bool
    route_optimization: bool
    mock_robot_speed: float
    perception_mode: str
    grasp_policy: str
    push_policy: str
    vlm_grounding: bool

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings,
                                   file_secret_settings):
        return init_settings, env_settings, InitSettingsSource(settings_cls, init_kwargs=load_tunables())

    def tunables(self) -> dict:
        return {key: getattr(self, key) for key in load_tunables()}

    def restore_tunables(self, baseline: dict) -> None:
        for key, value in baseline.items():
            setattr(self, key, value)


settings = Settings()
TUNABLES_BASELINE = settings.tunables()
