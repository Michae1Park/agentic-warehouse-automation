from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://warehouse:warehouse@localhost:5432/warehouse"
    cors_origins: list[str] = ["http://localhost:5173"]
    llm_base_url: str = "http://localhost:8001/v1"
    llm_model: str = "qwen3.8-27b"
    llm_thinking: bool = False
    llm_thinking_budget: int | None = None
    agent_max_iterations: int = 40
    agent_recipes: bool = True
    agent_policies: bool = False
    agent_allocator: bool = False
    agent_preview: bool = False
    agent_closeout: bool = False
    shift_solvers: list[str] = ["allocate", "preempt", "resolve", "flag", "put_away"]
    agent_temperature: float = 0.2
    agent_harness: set[str] = set()
    llm_context_tokens: int = 32768
    compaction_threshold: float = 0.8
    compaction_tokens: int | None = None
    stall_tool_calls: int = 3
    robot_ids: list[str] = ["amr-01"]
    sim_time_scale: float = 1.0
    mock_robot_speed: float = 1.2
    pick_max_attempts: int = 3
    nav_max_attempts: int = 3
    recovery_enabled: bool = True
    route_optimization: bool = True
    seed_sql_path: str = "/srv/db/02_seed.sql"
    robot_backend: str = "mock"
    perception_mode: str = "vlm"
    grasp_policy: str = "scripted"
    push_policy: str = "expert"
    vlm_grounding: bool = True
    isaac_url: str = "http://localhost:8020"
    agent_token_budget: int = 0
    agent_time_budget_s: float = 0
    agent_allowed_tiers: set[str] = {"read", "plan", "actuate", "destructive"}
    agent_approval_tiers: set[str] = {"destructive"}
    approval_timeout_s: float = 300
    injection_defense: bool = True
    gpu_cost_per_hour: float = 1.0
    otel_endpoint: str = ""
    sim_scenario: str = "default"
    sim_seed: int = 0
    sim_robot_paused: bool = False
    sim_hold_order: int | None = None
    sim_message_due: bool = False


settings = Settings()
