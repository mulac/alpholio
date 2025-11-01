from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Manages application settings and secrets."""

    TRADING212_ISA_API_KEY: str
    TRADING212_INVEST_API_KEY: str
    TRADING212_INVEST_SECRET_KEY: str

    LOG_LEVEL: str = "DEBUG"

    DB: str = ":memory:"

    class Config:
        env_file = ".env"


settings = Settings()
