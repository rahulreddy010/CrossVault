from functools import lru_cache
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "CrossVault"
    app_env: str = "development"
    secret_key: str = "development-only-change-me"
    database_url: str = "postgresql+psycopg://crossvault:change-me@localhost:5432/crossvault"
    shop_url: str = "http://127.0.0.1:8005"
    bank_url: str = "http://127.0.0.1:8004"
    bank_mail_mode: Literal["mailpit", "smtp"] = "mailpit"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from_email: str = ""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @model_validator(mode="after")
    def require_private_production_secret(self) -> "Settings":
        if self.app_env.lower() == "production" and (
            len(self.secret_key) < 32 or self.secret_key == "development-only-change-me"
        ):
            raise ValueError("Production requires a private SECRET_KEY of at least 32 characters.")
        mail_values = (self.smtp_host.strip(), self.smtp_username.strip(), self.smtp_password.strip())
        if any(mail_values) and not all(mail_values):
            raise ValueError("SMTP_HOST, SMTP_USERNAME, and SMTP_PASSWORD must be configured together.")
        if self.bank_mail_mode == "smtp" and not self.otp_email_configured:
            raise ValueError("BANK_MAIL_MODE=smtp requires complete SMTP credentials.")
        return self

    @property
    def otp_email_configured(self) -> bool:
        return bool(self.smtp_host.strip() and self.smtp_username.strip() and self.smtp_password.strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
