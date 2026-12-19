"""
Application configuration management using Pydantic Settings.
Loads configuration from environment variables with type validation.
"""

from typing import Dict, Literal, Optional
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_env: Literal["development", "staging", "production"] = Field(
        default="development",
        description="Application environment",
    )
    log_level: str = Field(default="INFO", description="Logging level")
    debug: bool = Field(default=False, description="Debug mode")

    # LLM Provider
    anthropic_api_key: Optional[str] = Field(
        default=None,
        description="Anthropic API key. If unset, the SDK falls back to ANTHROPIC_AUTH_TOKEN "
        "or an `ant auth login` profile.",
    )
    llm_gateway_url: Optional[str] = Field(
        default=None,
        description="LiteLLM gateway root, e.g. http://localhost:4000. When set, every model "
        "call goes through the gateway and model names are its aliases.",
    )
    llm_gateway_key: Optional[str] = Field(
        default=None,
        description="Key the gateway accepts (its LITELLM_MASTER_KEY or a virtual key)",
    )
    llm_model: str = Field(
        default="claude-opus-5-5",
        description="Default model for every agent: a Claude model ID, or a gateway alias "
        "such as agent-default when LLM_GATEWAY_URL is set",
    )
    llm_agent_models: Dict[str, str] = Field(
        default_factory=dict,
        description='Per-agent overrides as JSON, e.g. {"triage": "agent-fast"}. '
        "Agents: triage, billing, technical, account, escalation.",
    )
    llm_max_tokens: int = Field(default=4096, description="Maximum tokens for LLM")
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        default="medium",
        description="Reasoning effort (output_config.effort)",
    )
    llm_refusal_fallback: bool = Field(
        default=True,
        description="Use server-side refusal fallbacks. Turn off when routing through a "
        "proxy that does not forward beta parameters.",
    )
    llm_temperature: float = Field(
        default=0.0,
        description="Only used by the mock client; current Claude models reject sampling params",
    )
    llm_max_retries: int = Field(default=3, description="Maximum retries for LLM calls")
    llm_timeout_seconds: int = Field(default=30, description="LLM request timeout")

    # Rate Limiting
    rate_limit_requests_per_minute: int = Field(
        default=60,
        description="Rate limit for requests per minute",
    )
    rate_limit_tokens_per_minute: int = Field(
        default=100000,
        description="Rate limit for tokens per minute",
    )

    # Observability
    otel_enabled: bool = Field(default=True, description="Enable OpenTelemetry")
    otel_exporter: Literal["console", "jaeger", "otlp"] = Field(
        default="console",
        description="OpenTelemetry exporter type",
    )
    metrics_port: int = Field(default=9090, description="Prometheus metrics port")

    # Mock Mode
    use_mock_tools: bool = Field(default=True, description="Use mock tools for testing")
    use_mock_llm: bool = Field(default=False, description="Use mock LLM responses")

    # Evaluation
    eval_dataset_path: str = Field(
        default="tests/evaluation/datasets",
        description="Path to evaluation datasets",
    )
    eval_run_on_ci: bool = Field(
        default=True,
        description="Run evaluation in CI",
    )
    eval_sample_size: int = Field(
        default=50,
        description="Sample size for CI evaluation",
    )

    # API
    api_host: str = Field(default="0.0.0.0", description="API host")
    api_port: int = Field(default=8000, description="API port")
    api_reload: bool = Field(default=True, description="Auto-reload in development")

    @property
    def is_production(self) -> bool:
        """Check if running in production environment."""
        return self.app_env == "production"

    @property
    def is_development(self) -> bool:
        """Check if running in development environment."""
        return self.app_env == "development"

    @property
    def is_staging(self) -> bool:
        """Check if running in staging environment."""
        return self.app_env == "staging"


# Singleton instance
settings = Settings()
