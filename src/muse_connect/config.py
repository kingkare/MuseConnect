"""Application configuration via environment variables."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from muse_connect.models import VoiceMode

DEFAULT_TTS_VOICE = "zh-CN-XiaoxiaoNeural"
DEFAULT_CARTESIA_VERSION = "2026-08-14"
ApiMode = Literal["side", "main", "ephemeral"]


def _parse_csv_set(raw: str) -> set[str]:
    return {item.strip() for item in raw.split(",") if item.strip()}


def _parse_csv_list(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Server & runtime
    muse_connect_host: str = Field(default="0.0.0.0", alias="MUSE_CONNECT_HOST")
    muse_connect_port: int = Field(default=8080, alias="MUSE_CONNECT_PORT")
    muse_connect_data_dir: Path = Field(default=Path("./data"), alias="MUSE_CONNECT_DATA_DIR")
    muse_connect_mock: bool = Field(default=False, alias="MUSE_CONNECT_MOCK")
    muse_connect_log_level: str = Field(default="INFO", alias="MUSE_CONNECT_LOG_LEVEL")

    # Web Admin security
    admin_token: str = Field(default="", alias="ADMIN_TOKEN")

    # OpenAI / Anthropic compatibility API
    api_enabled: bool = Field(default=True, alias="API_ENABLED")
    api_keys: str = Field(default="", alias="API_KEYS", repr=False)
    api_default_mode: ApiMode = Field(default="side", alias="API_DEFAULT_MODE")
    api_tools_enabled: bool = Field(default=True, alias="API_TOOLS_ENABLED")
    api_max_prompt_chars: int = Field(default=200000, alias="API_MAX_PROMPT_CHARS", ge=4000, le=2000000)
    api_side_idle_hours: int = Field(default=72, alias="API_SIDE_IDLE_HOURS", ge=0, le=8760)
    api_files_enabled: bool = Field(default=True, alias="API_FILES_ENABLED")
    api_file_max_bytes: int = Field(default=2097152, alias="API_FILE_MAX_BYTES", ge=1024, le=33554432)
    api_file_total_bytes: int = Field(
        default=20971520, alias="API_FILE_TOTAL_BYTES", ge=1024, le=536870912
    )
    api_file_ttl_hours: int = Field(default=24, alias="API_FILE_TTL_HOURS", ge=1, le=720)
    api_conversations_enabled: bool = Field(default=True, alias="API_CONVERSATIONS_ENABLED")
    api_lock_timeout_sec: int = Field(default=120, alias="API_LOCK_TIMEOUT_SEC", ge=1, le=900)
    api_tool_validation: bool = Field(default=True, alias="API_TOOL_VALIDATION")
    api_tool_repair_retries: int = Field(default=1, alias="API_TOOL_REPAIR_RETRIES", ge=0, le=3)
    api_tool_repeat_limit: int = Field(default=3, alias="API_TOOL_REPEAT_LIMIT", ge=0, le=20)
    api_tool_nudge: bool = Field(default=True, alias="API_TOOL_NUDGE")
    api_rate_limit_per_min: int = Field(default=0, alias="API_RATE_LIMIT_PER_MIN", ge=0, le=6000)
    api_max_concurrency: int = Field(default=8, alias="API_MAX_CONCURRENCY", ge=1, le=64)
    api_retry_max: int = Field(default=2, alias="API_RETRY_MAX", ge=0, le=5)

    # Proxy settings
    proxy_enabled: bool | None = Field(default=None, alias="PROXY_ENABLED")
    proxy_only: bool = Field(default=False, alias="PROXY_ONLY")
    http_proxy: str = Field(default="", alias="HTTP_PROXY")
    https_proxy: str = Field(default="", alias="HTTPS_PROXY")
    muse_proxy: str = Field(default="", alias="MUSE_PROXY")
    telegram_proxy: str = Field(default="", alias="TELEGRAM_PROXY")
    stt_proxy: str = Field(default="", alias="STT_PROXY")
    tts_proxy: str = Field(default="", alias="TTS_PROXY")
    onebot_media_proxy: str = Field(default="", alias="ONEBOT_MEDIA_PROXY")
    no_proxy: str = Field(
        default="localhost,127.0.0.1,::1,host.docker.internal", alias="NO_PROXY"
    )

    @field_validator("proxy_enabled", mode="before")
    @classmethod
    def _auto_proxy_when_empty(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    # Muse upstream
    muse_cookie: str = Field(default="", alias="MUSE_COOKIE")
    muse_watch_interval_sec: float = Field(default=2.5, alias="MUSE_WATCH_INTERVAL_SEC")
    muse_reply_timeout_sec: float = Field(default=240.0, alias="MUSE_REPLY_TIMEOUT_SEC")
    muse_reply_quiet_sec: float = Field(default=1.5, alias="MUSE_REPLY_QUIET_SEC")
    muse_media_quiet_sec: float = Field(default=15.0, alias="MUSE_MEDIA_QUIET_SEC")
    muse_interject_enabled: bool = Field(default=True, alias="MUSE_INTERJECT_ENABLED")
    muse_yolo_mode: bool = Field(default=False, alias="MUSE_YOLO_MODE")

    # Proactive push
    proactive_push_enabled: bool = Field(default=True, alias="PROACTIVE_PUSH_ENABLED")
    proactive_push_targets: str = Field(
        default="qq,qq_bot,telegram,feishu,dingtalk,discord", alias="PROACTIVE_PUSH_TARGETS"
    )
    proactive_push_routes: str = Field(default="", alias="PROACTIVE_PUSH_ROUTES")
    proactive_forward_mode: str = Field(default="all_unhandled", alias="PROACTIVE_FORWARD_MODE")
    proactive_watch_bound_sessions: bool = Field(
        default=True, alias="PROACTIVE_WATCH_BOUND_SESSIONS"
    )
    proactive_include_source_prefix: bool = Field(
        default=False, alias="PROACTIVE_INCLUDE_SOURCE_PREFIX"
    )

    # QQ OneBot v11
    onebot_enabled: bool = Field(default=False, alias="ONEBOT_ENABLED")
    onebot_mode: str = Field(default="reverse", alias="ONEBOT_MODE")  # reverse | forward
    onebot_forward_ws_url: str = Field(
        default="ws://127.0.0.1:3001", alias="ONEBOT_FORWARD_WS_URL"
    )
    onebot_access_token: str = Field(default="", alias="ONEBOT_ACCESS_TOKEN")
    qq_admin_users: str = Field(default="", alias="QQ_ADMIN_USERS")
    qq_allowed_users: str = Field(default="", alias="QQ_ALLOWED_USERS")
    qq_allowed_groups: str = Field(default="", alias="QQ_ALLOWED_GROUPS")

    # Telegram Bot API
    telegram_enabled: bool = Field(default=False, alias="TELEGRAM_ENABLED")
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_admin_users: str = Field(default="", alias="TELEGRAM_ADMIN_USERS")
    telegram_allowed_users: str = Field(default="", alias="TELEGRAM_ALLOWED_USERS")
    telegram_allowed_groups: str = Field(default="", alias="TELEGRAM_ALLOWED_GROUPS")
    telegram_sync_commands: bool = Field(default=True, alias="TELEGRAM_SYNC_COMMANDS")
    telegram_reactions_enabled: bool = Field(default=True, alias="TELEGRAM_REACTIONS_ENABLED")
    telegram_reaction_approvals: bool = Field(default=True, alias="TELEGRAM_REACTION_APPROVALS")
    telegram_parse_mode: str = Field(default="HTML", alias="TELEGRAM_PARSE_MODE")

    # Official QQ Bot (OpenAPI v2: WebSocket + Webhook Ed25519)
    qq_bot_enabled: bool = Field(default=False, alias="QQ_BOT_ENABLED")
    qq_bot_app_id: str = Field(default="", alias="QQ_BOT_APP_ID")
    qq_bot_client_secret: str = Field(default="", alias="QQ_BOT_CLIENT_SECRET")
    qq_bot_mode: str = Field(default="websocket", alias="QQ_BOT_MODE")  # websocket | webhook
    qq_bot_sandbox: bool = Field(default=False, alias="QQ_BOT_SANDBOX")
    qq_bot_admin_users: str = Field(default="", alias="QQ_BOT_ADMIN_USERS")
    qq_bot_allowed_users: str = Field(default="", alias="QQ_BOT_ALLOWED_USERS")
    qq_bot_allowed_groups: str = Field(default="", alias="QQ_BOT_ALLOWED_GROUPS")

    # Feishu / Lark (Long Connection WebSocket + Webhook)
    feishu_enabled: bool = Field(default=False, alias="FEISHU_ENABLED")
    feishu_app_id: str = Field(default="", alias="FEISHU_APP_ID")
    feishu_app_secret: str = Field(default="", alias="FEISHU_APP_SECRET")
    feishu_mode: str = Field(
        default="long_connection", alias="FEISHU_MODE"
    )  # long_connection | webhook
    feishu_domain: str = Field(default="feishu", alias="FEISHU_DOMAIN")  # feishu | lark
    feishu_verification_token: str = Field(default="", alias="FEISHU_VERIFICATION_TOKEN")
    feishu_encrypt_key: str = Field(default="", alias="FEISHU_ENCRYPT_KEY")
    feishu_admin_users: str = Field(default="", alias="FEISHU_ADMIN_USERS")
    feishu_allowed_users: str = Field(default="", alias="FEISHU_ALLOWED_USERS")
    feishu_allowed_groups: str = Field(default="", alias="FEISHU_ALLOWED_GROUPS")

    # DingTalk (Stream Mode)
    dingtalk_enabled: bool = Field(default=False, alias="DINGTALK_ENABLED")
    dingtalk_client_id: str = Field(default="", alias="DINGTALK_CLIENT_ID")
    dingtalk_client_secret: str = Field(default="", alias="DINGTALK_CLIENT_SECRET")
    dingtalk_robot_code: str = Field(default="", alias="DINGTALK_ROBOT_CODE")
    dingtalk_admin_users: str = Field(default="", alias="DINGTALK_ADMIN_USERS")
    dingtalk_allowed_users: str = Field(default="", alias="DINGTALK_ALLOWED_USERS")
    dingtalk_allowed_groups: str = Field(default="", alias="DINGTALK_ALLOWED_GROUPS")

    # Discord (Gateway v10 + REST v10)
    discord_enabled: bool = Field(default=False, alias="DISCORD_ENABLED")
    discord_bot_token: str = Field(default="", alias="DISCORD_BOT_TOKEN")
    discord_admin_users: str = Field(default="", alias="DISCORD_ADMIN_USERS")
    discord_allowed_users: str = Field(default="", alias="DISCORD_ALLOWED_USERS")
    discord_allowed_groups: str = Field(default="", alias="DISCORD_ALLOWED_GROUPS")

    # Update checker
    update_check_repo: str = Field(default="znc15/MuseConnect", alias="UPDATE_CHECK_REPO")

    # ACP v1 (Agent Client Protocol) & Remote Bridge
    acp_enabled: bool = Field(default=True, alias="ACP_ENABLED")
    acp_default_mode: str = Field(default="local_coding", alias="ACP_DEFAULT_MODE")
    acp_approval_mode: str = Field(default="ask", alias="ACP_APPROVAL_MODE")
    acp_allow_outside_cwd: bool = Field(default=False, alias="ACP_ALLOW_OUTSIDE_CWD")
    acp_project_instructions: bool = Field(default=True, alias="ACP_PROJECT_INSTRUCTIONS")
    acp_persist_sessions: bool = Field(default=True, alias="ACP_PERSIST_SESSIONS")
    acp_compact_threshold_chars: int = Field(default=240000, alias="ACP_COMPACT_THRESHOLD_CHARS")
    acp_warm_pool_size: int = Field(default=1, alias="ACP_WARM_POOL_SIZE")
    acp_remote_url: str = Field(default="", alias="ACP_REMOTE_URL")
    acp_remote_token: str = Field(default="", alias="ACP_REMOTE_TOKEN")

    # Speech-to-Text (OpenAI compatible)
    stt_api_base_url: str = Field(default="", alias="STT_API_BASE_URL")
    stt_api_key: str = Field(default="", alias="STT_API_KEY")
    stt_model: str = Field(default="whisper-1", alias="STT_MODEL")
    stt_language: str = Field(default="zh", alias="STT_LANGUAGE")

    # Text-to-Speech
    tts_provider: str = Field(default="edge", alias="TTS_PROVIDER")
    tts_api_base_url: str = Field(default="", alias="TTS_API_BASE_URL")
    tts_api_key: str = Field(default="", alias="TTS_API_KEY")
    tts_model: str = Field(default="", alias="TTS_MODEL")
    tts_language: str = Field(default="", alias="TTS_LANGUAGE")
    tts_voice: str = Field(default=DEFAULT_TTS_VOICE, alias="TTS_VOICE")
    tts_rate: str = Field(default="+0%", alias="TTS_RATE")
    tts_default_mode: VoiceMode = Field(default=VoiceMode.AUTO, alias="TTS_DEFAULT_MODE")
    tts_cartesia_version: str = Field(default=DEFAULT_CARTESIA_VERSION, alias="TTS_CARTESIA_VERSION")
    tts_custom_headers: str = Field(default="", alias="TTS_CUSTOM_HEADERS")
    tts_custom_body: str = Field(default="", alias="TTS_CUSTOM_BODY")

    @property
    def data_dir(self) -> Path:
        return self.muse_connect_data_dir.expanduser().resolve()

    @property
    def db_path(self) -> Path:
        return self.data_dir / "muse_connect.db"

    @property
    def muse_config_dir(self) -> Path:
        return self.data_dir / "muse-cli"

    @property
    def cookies_file(self) -> Path:
        return self.muse_config_dir / "cookies.txt"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def effective_proxy(self) -> str | None:
        for candidate in (self.muse_proxy, self.https_proxy, self.http_proxy):
            if candidate and candidate.strip():
                return candidate.strip()
        return None

    @property
    def push_targets(self) -> list[str]:
        return [t.lower() for t in _parse_csv_list(self.proactive_push_targets)]

    @property
    def qq_admins(self) -> set[str]:
        return _parse_csv_set(self.qq_admin_users)

    @property
    def qq_users(self) -> set[str]:
        return self.qq_admins | _parse_csv_set(self.qq_allowed_users)

    @property
    def qq_groups(self) -> set[str]:
        return _parse_csv_set(self.qq_allowed_groups)

    @property
    def telegram_admins(self) -> set[str]:
        return _parse_csv_set(self.telegram_admin_users)

    @property
    def telegram_users(self) -> set[str]:
        return self.telegram_admins | _parse_csv_set(self.telegram_allowed_users)

    @property
    def telegram_groups(self) -> set[str]:
        return _parse_csv_set(self.telegram_allowed_groups)

    @property
    def qq_bot_admins(self) -> set[str]:
        return _parse_csv_set(self.qq_bot_admin_users)

    @property
    def qq_bot_users(self) -> set[str]:
        return self.qq_bot_admins | _parse_csv_set(self.qq_bot_allowed_users)

    @property
    def qq_bot_groups(self) -> set[str]:
        return _parse_csv_set(self.qq_bot_allowed_groups)

    @property
    def feishu_admins(self) -> set[str]:
        return _parse_csv_set(self.feishu_admin_users)

    @property
    def feishu_users(self) -> set[str]:
        return self.feishu_admins | _parse_csv_set(self.feishu_allowed_users)

    @property
    def feishu_groups(self) -> set[str]:
        return _parse_csv_set(self.feishu_allowed_groups)

    @property
    def dingtalk_admins(self) -> set[str]:
        return _parse_csv_set(self.dingtalk_admin_users)

    @property
    def dingtalk_users(self) -> set[str]:
        return self.dingtalk_admins | _parse_csv_set(self.dingtalk_allowed_users)

    @property
    def dingtalk_groups(self) -> set[str]:
        return _parse_csv_set(self.dingtalk_allowed_groups)

    @property
    def discord_admins(self) -> set[str]:
        return _parse_csv_set(self.discord_admin_users)

    @property
    def discord_users(self) -> set[str]:
        return self.discord_admins | _parse_csv_set(self.discord_allowed_users)

    @property
    def discord_groups(self) -> set[str]:
        return _parse_csv_set(self.discord_allowed_groups)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.muse_config_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
