import os
from typing import List
from pydantic import AnyHttpUrl, Field, SecretStr, validator
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    DATABASE_URL: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/murad_sweets",
        description="Database connection URL. For Postgres, use postgresql+asyncpg://"
    )
    APP_ENV: str = Field(default="development")
    FRONTEND_ORIGIN: str = Field(default="http://localhost:3000")
    CORS_ORIGINS: str = Field(
        default="",
        description="Comma-separated list of allowed CORS origins. If empty, defaults to FRONTEND_ORIGIN + localhost."
    )
    JWT_SECRET: str = Field(default="supersecret_replace_this_in_production_92138402138")
    JWT_ALGORITHM: str = Field(default="HS256")
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=720)  # 12 hours

    # Email (Resend)
    RESEND_API_KEY: str = Field(default="")
    EMAIL_FROM: str = Field(default="Murad Sweets <onboarding@resend.dev>")
    OWNER_NOTIFICATION_EMAIL: str = Field(default="sherwindesouza9@gmail.com")

    # Stripe Settings
    STRIPE_SECRET_KEY: str = Field(default="")
    STRIPE_WEBHOOK_SECRET: str = Field(default="")

    # Supabase Storage (product image migration / storage)
    SUPABASE_URL: str = Field(
        default="",
        description=(
            "Supabase project URL, e.g. https://<project-ref>.supabase.co. "
            "Used by scripts/migrate_images_to_supabase.py."
        ),
    )
    SUPABASE_SERVICE_ROLE_KEY: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Supabase service_role key (server-side only). Required for the image "
            "migration script. Never commit, log, or expose this value."
        ),
    )
    SUPABASE_STORAGE_BUCKET: str = Field(
        default="product-images",
        description="Supabase Storage bucket that holds product images.",
    )

    @property
    def cors_origins_list(self) -> List[str]:
        """Parse CORS_ORIGINS into a deduplicated list. Falls back to FRONTEND_ORIGIN + localhost."""
        origins = set()
        if self.CORS_ORIGINS:
            for origin in self.CORS_ORIGINS.split(","):
                origin = origin.strip()
                if origin:
                    origins.add(origin)
        # Always include FRONTEND_ORIGIN and common local dev origins
        origins.add(self.FRONTEND_ORIGIN)
        origins.add("http://localhost:3000")
        origins.add("http://127.0.0.1:3000")
        return list(origins)

    @property
    def async_database_url(self) -> str:
        url = self.DATABASE_URL
        # If user provides postgresql:// or postgres://, convert to asyncpg driver
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        elif url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql+asyncpg://", 1)
        return url

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = True

settings = Settings()
