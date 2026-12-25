from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    ibkr_flex_token: SecretStr | None = None
    ibkr_flex_query_id: str | None = None
    ibkr_account_id: str | None = None
    ibkr_timezone: str = "Europe/London"

    def credentials(self, label):
        key = getattr(self, f"trading212_{label}_api_key")
        secret = getattr(self, f"trading212_{label}_secret_key")
        if not key or not secret:
            raise ValueError(f"Missing Trading 212 key or secret for {label}")
        return key.get_secret_value(), secret.get_secret_value()
