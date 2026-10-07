"""Charger la configuration locale ou fournie par l'environnement du conteneur."""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    """Décrire les paramètres nécessaires au démarrage de l'API et de PostgreSQL."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = "Crin Serein API"
    postgres_host: str = Field(default="127.0.0.1", min_length=1)
    postgres_port: int = Field(default=5434, gt=0, le=65535)
    postgres_db: str = Field(default="crin_serein", min_length=1)
    postgres_user: str = Field(default="crin_serein_app", min_length=1)
    postgres_password: SecretStr | None = Field(default=None, min_length=1)
    postgres_password_file: Path | None = None
    # Interdire les modes TLS susceptibles d'accepter un serveur non vérifié.
    postgres_sslmode: Literal["verify-full"] = "verify-full"
    postgres_sslrootcert: Path

    @model_validator(mode="after")
    def load_database_secret(self) -> Self:
        """Lire un secret monté sans inclure son contenu dans les erreurs de configuration."""
        if self.postgres_password_file is not None:
            if self.postgres_password is not None:
                raise ValueError(
                    "Choisir POSTGRES_PASSWORD ou POSTGRES_PASSWORD_FILE, pas les deux"
                )
            try:
                password = self.postgres_password_file.read_text(encoding="utf-8").rstrip("\r\n")
            except OSError:
                raise ValueError("Le fichier du secret PostgreSQL est inaccessible") from None
            if not password:
                raise ValueError("Le secret PostgreSQL ne peut pas être vide")
            self.postgres_password = SecretStr(password)
        if self.postgres_password is None:
            raise ValueError("Un secret PostgreSQL est obligatoire")
        if not self.postgres_sslrootcert.is_file():
            raise ValueError("Le certificat de confiance PostgreSQL est inaccessible")
        return self

    @property
    def database_url(self) -> URL:
        """Construire l'URL sans concaténer ni exposer le mot de passe."""
        assert self.postgres_password is not None
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )

    @property
    def database_connect_args(self) -> dict[str, int | str]:
        """Exiger TLS et vérifier à la fois l'autorité et le nom du serveur PostgreSQL."""
        return {
            "connect_timeout": 3,
            "sslmode": self.postgres_sslmode,
            "sslrootcert": str(self.postgres_sslrootcert),
        }


@lru_cache
def get_settings() -> Settings:
    """Partager une configuration validée dans le processus de l'API."""
    return Settings()
