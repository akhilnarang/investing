"""Settings for the whole app, from the environment and `.env` (or INVESTING_ENV_FILE).

The real environment wins over the file. `.env.example` lists every key.
"""
import os
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = Path(os.environ.get("INVESTING_ENV_FILE") or ROOT / ".env")

# Requests per window of seconds, written "30/60" rather than as JSON.
Rate = Annotated[tuple[int, int], NoDecode]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INVESTING_", env_file=ENV_FILE, env_file_encoding="utf-8",
                                      env_ignore_empty=True, extra="ignore")

    # A browser agent by default: NSE's WAF stalls other agents and KFintech's CDN refuses them.
    user_agent: str = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/154.0.0.0 Safari/537.36")
    # Yahoo's chart API answers 429 to a full browser agent without a browser session, and to curl's.
    yahoo_user_agent: str = "Mozilla/5.0"

    db: Path = ROOT / "data" / "investing.sqlite3"
    cache: Path = Path.home() / ".cache" / "investing"

    # Local IPs to bind outgoing sockets to, comma separated; see core/egress.py.
    addresses: Annotated[list[str], NoDecode] = []

    # Per client address. A count of 0 turns a limit off.
    rate_limit_api: Rate = (120, 60)
    rate_limit_nse: Rate = (30, 60)
    rate_limit_allotment: Rate = (60, 60)
    rate_limit_analyze: Rate = (10, 600)

    # Header carrying the client address, set by a proxy that overwrites it on every request. When unset,
    # uvicorn's address is used, and with --forwarded-allow-ips='*' the client can choose it.
    client_ip_header: str = ""

    # Zerodha Console session for the coin-tradebook tool. The tool prompts when unset.
    console_cookie: str = Field("", validation_alias="CONSOLE_COOKIE")
    console_csrf: str = Field("", validation_alias="CONSOLE_CSRF")

    # Prospectus analysis.
    openai_api_key: SecretStr | None = Field(None, validation_alias="OPENAI_API_KEY")
    openai_base_url: str = Field("https://api.openai.com/v1", validation_alias="OPENAI_BASE_URL")
    # The prospectus tables share the main database by default so an analysis can join to its ISIN.
    rhp_database_path: Path | None = Field(None, validation_alias="RHP_DATABASE_PATH")
    rhp_default_model: str = Field("gpt-5.6-terra", validation_alias="RHP_DEFAULT_MODEL")
    rhp_default_retries: int = Field(2, ge=0, le=5, validation_alias="RHP_DEFAULT_RETRIES")
    rhp_max_pdf_bytes: int = Field(50_000_000, ge=1_000_000, le=500_000_000, validation_alias="RHP_MAX_PDF_BYTES")
    rhp_section_concurrency: int = Field(4, ge=1, le=10, validation_alias="RHP_SECTION_CONCURRENCY")
    rhp_job_concurrency: int = Field(1, ge=1, le=10, validation_alias="RHP_JOB_CONCURRENCY")
    rhp_api_tokens: SecretStr | None = Field(None, validation_alias="RHP_API_TOKENS")

    # IPO allotment lookups.
    ipo_allotment_timeout_seconds: float = Field(15.0, gt=0, le=60, validation_alias="IPO_ALLOTMENT_TIMEOUT_SECONDS")
    ipo_allotment_catalogue_ttl_seconds: int = Field(300, ge=0, le=3600,
                                                     validation_alias="IPO_ALLOTMENT_CATALOGUE_TTL_SECONDS")
    # An HTTP proxy used only to fetch KFintech's issue list. Their CDN can cache an error at one
    # edge, and a proxy exiting elsewhere reaches a good copy. PAN lookups never use it.
    kfintech_proxy_url: str | None = Field(None, validation_alias="KFINTECH_PROXY_URL")
    # The same for Purva, but for every request: it answers 403 to cloud provider addresses.
    # HTTPS is tunnelled, so the proxy never sees a PAN.
    purva_proxy_url: str | None = Field(None, validation_alias="PURVA_PROXY_URL")

    @field_validator("db", "cache", "rhp_database_path", mode="before")
    @classmethod
    def _path(cls, value: Any) -> Any:
        """~ is expanded and a relative path is taken from the repo root."""
        return ROOT / Path(value).expanduser() if isinstance(value, str) else value

    @field_validator("addresses", mode="before")
    @classmethod
    def _split(cls, value: Any) -> Any:
        return [a.strip() for a in value.split(",") if a.strip()] if isinstance(value, str) else value

    @field_validator("rate_limit_api", "rate_limit_nse", "rate_limit_allotment", "rate_limit_analyze",
                     mode="before")
    @classmethod
    def _rate(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        try:
            count, seconds = (int(part) for part in value.split("/"))
        except ValueError as exc:
            raise ValueError("must look like 30/60 (requests/seconds)") from exc
        if seconds < 1:
            raise ValueError("must have a window of at least 1 second")
        return count, seconds

    @field_validator("client_ip_header")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @property
    def rhp_db(self) -> Path:
        return self.rhp_database_path or self.db

    def api_tokens(self) -> set[str]:
        if self.rhp_api_tokens is None:
            return set()
        return {token.strip() for token in self.rhp_api_tokens.get_secret_value().split(",") if token.strip()}

    @property
    def analysis_enabled(self) -> bool:
        """Whether this deployment accepts new analyses: bearer tokens and an OpenAI key are both configured."""
        return bool(self.api_tokens()) and self.openai_api_key is not None and bool(
            self.openai_api_key.get_secret_value())

    def require_openai_api_key(self) -> str:
        if self.openai_api_key is None or not self.openai_api_key.get_secret_value():
            raise RuntimeError("OPENAI_API_KEY is not set.")
        return self.openai_api_key.get_secret_value()


settings = Settings()
