from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ACCOUNTS = ("isa", "invest", "monzo", "ibkr")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    db: Path = Path("data/alpholio.sqlite")
    trading212_isa_api_key: SecretStr | None = None
    trading212_isa_secret_key: SecretStr | None = None
    trading212_invest_api_key: SecretStr | None = None
    trading212_invest_secret_key: SecretStr | None = None

    monzo_client_id: str | None = None
    monzo_client_secret: SecretStr | None = None
    monzo_account_id: str | None = None
    monzo_token_file: Path = Path.home() / ".local/state/alpholio/monzo.json"
    monzo_token_seed: Path | None = None
    ibkr_flex_token: SecretStr | None = None
    ibkr_flex_query_id: str | None = None
    ibkr_account_id: str | None = None
    ibkr_timezone: str = "Europe/London"

    alpholio_host: str = "127.0.0.1"
    alpholio_port: int = Field(default=8080, ge=1, le=65535)
    sync_accounts: str = ""
    sync_interval: int = Field(default=0, ge=0)
    monzo_label: str = "default"
    ibkr_label: str = "default"
    price_series: Path | None = None
    price_cache: Path | None = None
    base_currency: str = "GBP"

    def credentials(self, label):
        key = getattr(self, f"trading212_{label}_api_key")
        secret = getattr(self, f"trading212_{label}_secret_key")
        if not key or not secret:
            raise ValueError(f"Missing Trading 212 key or secret for {label}")
        return key.get_secret_value(), secret.get_secret_value()

    def accounts(self):
        names = []
        for item in self.sync_accounts.split(","):
            name = item.strip().lower()
            if not name:
                continue
            if name not in ACCOUNTS:
                raise ValueError("Unknown sync account")
            if name not in names:
                names.append(name)
        return tuple(names)
