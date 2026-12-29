from platform_common.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = "agent_factory"

    openai_api_key: str | None = None
    openai_model: str = "gpt-4o-mini"
    # Reports only: the AI check and "Upload my notes". Mail and voice use
    # `openai_model`. Override with REPORT_OPENAI_MODEL; empty = `openai_model`.
    report_openai_model: str = "gpt-6-luna"
    confidence_threshold: float = 0.6  # below this, the agent flags escalation
    auto_send_confidence_threshold: float = 0.8  # mail agent: at/above this (and non-sensitive), a reply can auto-send

    # Internal service-to-service key (e.g. west-agent's background cron). A request
    # bearing this key skips the user-JWT scope check. Interim until client-credentials.
    internal_api_key: str | None = None


settings = Settings()
