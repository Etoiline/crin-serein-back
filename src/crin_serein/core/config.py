"""Charger et valider les réglages avant de démarrer l'API ou les migrations.

Les variables d'environnement et le fichier local .env alimentent Settings.
Les secrets peuvent venir de fichiers montés par Docker ; SecretStr masque leur
représentation. Les validateurs refusent les réglages incompatibles avec TLS,
les sessions ou l'envoi d'email, afin d'échouer au démarrage plutôt qu'au premier
formulaire. Aucun secret n'est copié vers les exemples de configuration.

Les réglages distinguent les valeurs publiques, les secrets et les durées exprimées en
secondes. Les contrôles croisés empêchent d'activer la démo, les traitements de compte
ou un transport email avec des paramètres incohérents entre eux.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from email_validator import EmailNotValidError, validate_email
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    """Décrire les paramètres PostgreSQL, web, sessions et transport email.

    Les valeurs locales facilitent le développement sur la boucle locale. Les
    modes de production sont explicitement validés : changer ENVIRONMENT ne suffit
    pas à remplacer un fournisseur SMTP ou à configurer le proxy HTTPS du web.
    """

    # Les autres variables du fichier .env peuvent appartenir à Compose et sont
    # ignorées ici. Les valeurs d'entrée restent masquées dans les erreurs textuelles.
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

    # PUBLIC_WEB_URL est l'origine canonique des liens email. ALLOWED_WEB_ORIGINS
    # est la liste exacte des origines acceptées pour CSRF, ports compris ; aucun
    # joker ni chemin applicatif n'est autorisé. Host ne décide jamais d'un lien.
    environment: Literal["development", "production"] = "development"
    public_web_url: str = "http://127.0.0.1:5174"
    allowed_web_origins: list[str] = ["http://127.0.0.1:5174", "http://localhost:5174"]
    auth_cookie_secure: bool = False
    # La démo n'utilise que sa base dédiée et interdit les parcours de compte/email.
    demo_mode: bool = False
    # Les plafonds incluent le carnet initial (3 chevaux, 40 soins et 7 règles).
    # Seul DEMO_MODE active ces contrôles ; le volume porte sur les photos stockées.
    demo_max_horses: int = Field(default=15, ge=3)
    demo_max_care_events: int = Field(default=200, ge=40)
    demo_max_reminders: int = Field(default=100, ge=7)
    demo_max_photo_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    demo_write_limit: int = Field(default=30, gt=0)
    demo_write_window_seconds: int = Field(default=60, ge=1, le=3600)
    # Le relais web authentifie ses en-têtes d'adresse cliente avec ce secret privé.
    # Uvicorn ignore les X-Forwarded-* fournis directement par un client.
    trusted_proxy_secret: SecretStr | None = Field(default=None, min_length=32)
    # Les durées sont en secondes : session ordinaire 1 h / 12 h ; option persistante
    # 7 jours / 30 jours. La base conserve les deux limites à la création de session.
    auth_idle_seconds: int = Field(default=3600, gt=0)
    auth_absolute_seconds: int = Field(default=43200, gt=0)
    auth_remember_idle_seconds: int = Field(default=604800, gt=0)
    auth_remember_absolute_seconds: int = Field(default=2592000, gt=0)
    # Le contexte anonyme de vingt minutes protège les formulaires avant connexion.
    # Les liens sont distincts : vingt-quatre heures de vérification, trente minutes
    # de récupération. Aucun de ces secrets n'accorde une connexion automatique.
    auth_anonymous_seconds: int = Field(default=1200, gt=0)
    verification_token_seconds: int = Field(default=86400, gt=0)
    reset_token_seconds: int = Field(default=1800, gt=0)
    # Les deux preuves de changement d'adresse partagent une fenêtre de trente
    # minutes ; la première confirmation ne prolonge pas l'échéance de la demande.
    email_change_token_seconds: int = Field(default=1800, gt=0)

    # Les quotas n'effacent aucune autre ligne pendant leur incrément. Une tâche
    # indépendante retire un lot expiré par minute, même sans transport email et
    # en démo ; sa désactivation permet de confier la purge à un ordonnanceur externe.
    rate_limit_cleanup_enabled: bool = True
    rate_limit_cleanup_interval_seconds: int = Field(default=60, ge=1, le=3600)
    rate_limit_cleanup_batch_size: int = Field(default=1000, ge=1, le=10000)

    # Un export complet garde un instantané SQL pendant sa préparation. Borner
    # données brutes, lignes et durée ; le téléchargement libère ensuite la base.
    # La capacité unique couvre aussi l'envoi pour éviter d'accumuler des fichiers.
    data_export_max_bytes: int = Field(default=64 * 1024 * 1024, ge=1, le=1024 * 1024 * 1024)
    data_export_max_rows: int = Field(default=100000, ge=1, le=1000000)
    data_export_timeout_seconds: int = Field(default=20, ge=1, le=300)
    data_export_download_seconds: int = Field(default=60, ge=1, le=600)

    # disabled refuse les parcours nécessitant un email. local cible la capture
    # Mailpit ; smtp utilise STARTTLS vérifié. Le mot de passe peut être fourni par
    # environnement ou par fichier monté, avec une seule source pour éviter l'ambiguïté.
    email_mode: Literal["disabled", "local", "smtp"] = "disabled"
    smtp_host: str = "mailpit"
    smtp_port: int = Field(default=1025, gt=0, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_password_file: Path | None = None
    email_from: str = "Crin Serein <noreply@crin-serein.test>"
    # Le support reçoit les annulations par email ; une adresse fictive est réservée
    # au développement. La production doit déclarer un contact réellement suivi.
    account_support_email: str = "support@crin-serein.test"
    account_jobs_enabled: bool = True
    account_jobs_interval_seconds: int = Field(default=60, ge=1, le=3600)

    @model_validator(mode="after")
    def validate_authentication(self) -> Self:
        """Vérifier la cohérence des origines, durées, cookies et réglages SMTP.

        HTTP est limité à la boucle locale en développement. Une origine canonique
        HTTPS exige déjà Secure ; en production, tous les liens sont HTTPS et le
        mode email local est interdit. Les erreurs expliquent le réglage refusé
        sans inclure sa valeur secrète ou une exception de lecture de fichier.
        """
        urls = [self.public_web_url, *self.allowed_web_origins]
        if self.demo_mode and (self.email_mode != "disabled" or self.account_jobs_enabled):
            raise ValueError("La démo exige EMAIL_MODE=disabled et ACCOUNT_JOBS_ENABLED=false")
        if self.trusted_proxy_secret is not None and not (
            self.trusted_proxy_secret.get_secret_value().isascii()
        ):
            raise ValueError("Le secret du relais doit utiliser uniquement des caractères ASCII")
        if not self.allowed_web_origins:
            raise ValueError("Au moins une origine web explicite est obligatoire")
        # Une origine est seulement schéma + hôte + port. Refuser identifiants,
        # chemins, paramètres et fragments évite des comparaisons CSRF ambiguës
        # et des liens email construits à partir d'une URL non canonique.
        for value in urls:
            parsed = urlsplit(value)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
                or "*" in value
            ):
                raise ValueError("Les origines web doivent être des origines HTTP(S) explicites")
            if parsed.scheme != "https" and (
                self.environment == "production"
                or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            ):
                raise ValueError("HTTP est réservé au développement sur la boucle locale")
        # Accepter une barre finale dans .env puis l'enlever des deux côtés permet
        # des comparaisons exactes avec l'en-tête Origin envoyé sans chemin.
        self.public_web_url = self.public_web_url.rstrip("/")
        if urlsplit(self.public_web_url).scheme == "https" and not self.auth_cookie_secure:
            raise ValueError("Une origine web HTTPS exige un cookie Secure")
        self.allowed_web_origins = [value.rstrip("/") for value in self.allowed_web_origins]
        if self.public_web_url not in self.allowed_web_origins:
            raise ValueError("PUBLIC_WEB_URL doit appartenir aux origines autorisées")
        if self.auth_idle_seconds > self.auth_absolute_seconds or (
            self.auth_remember_idle_seconds > self.auth_remember_absolute_seconds
        ):
            raise ValueError("L'inactivité ne peut dépasser la durée maximale de session")
        if self.environment == "production" and (
            not self.auth_cookie_secure or self.email_mode == "local"
        ):
            raise ValueError("La production exige les cookies Secure et interdit le SMTP local")
        if self.email_mode == "local" and self.smtp_host not in {
            "mailpit",
            "127.0.0.1",
            "localhost",
        }:
            raise ValueError("Le transport local doit cibler uniquement la boîte Mailpit locale")
        # Lire uniquement le secret explicitement configuré. rstrip retire la fin
        # de ligne du fichier, pas les espaces éventuels du mot de passe fournisseur.
        if self.smtp_password_file is not None:
            if self.smtp_password is not None:
                raise ValueError("Choisir SMTP_PASSWORD ou SMTP_PASSWORD_FILE, pas les deux")
            try:
                value = self.smtp_password_file.read_text(encoding="utf-8").rstrip("\r\n")
            except OSError:
                raise ValueError("Le secret SMTP est inaccessible") from None
            if not value:
                raise ValueError("Le secret SMTP ne peut être vide")
            self.smtp_password = SecretStr(value)
        if self.email_mode == "smtp" and not (
            self.smtp_username and self.smtp_password and self.smtp_password.get_secret_value()
        ):
            raise ValueError("Le transport SMTP TLS exige ses identifiants")
        # Un retour à la ligne pourrait injecter un autre en-tête dans le message.
        if "\r" in self.email_from or "\n" in self.email_from:
            raise ValueError("L'expéditeur ne peut contenir de retour à la ligne")
        try:
            self.account_support_email = validate_email(
                self.account_support_email,
                check_deliverability=False,
                test_environment=self.environment == "development",
            ).normalized
        except EmailNotValidError:
            raise ValueError("Le contact de suppression exige une adresse email valide") from None
        if self.environment == "production" and self.account_support_email.endswith(
            (".test", ".invalid", "@example.com", "@example.org", "@example.net")
        ):
            raise ValueError("La production exige un contact de suppression réellement configuré")
        return self

    @property
    def auth_cookie_name(self) -> str:
        """Choisir le nom renforcé du cookie lorsque Secure est disponible.

        Le préfixe __Host- exige aussi Path=/ et l'absence de Domain, appliqués par
        create_session. Sur HTTP local, un nom distinct évite d'imiter ce préfixe
        que les navigateurs refuseraient sans un transport sécurisé.
        """
        return "__Host-crin_session" if self.auth_cookie_secure else "crin_session"

    @model_validator(mode="after")
    def load_database_secret(self) -> Self:
        """Charger la source unique du mot de passe PostgreSQL et vérifier la CA.

        L'environnement est utilisé directement ou un fichier monté est lu ; leur
        présence simultanée est refusée. Les fins de ligne du fichier sont retirées
        et une valeur vide est refusée. Le certificat doit exister avant création
        du moteur, qui vérifiera ensuite le serveur avec sslmode=verify-full.
        """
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
        """Construire les paramètres de connexion avec l'objet URL de SQLAlchemy.

        URL.create traite correctement les caractères spéciaux du secret, sans
        concaténation manuelle ni ajout dans un message d'erreur. Le démasquage
        explicite a lieu uniquement pour fournir le mot de passe au pilote.
        """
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
        """Fournir au pilote les exigences TLS et un délai de connexion court.

        verify-full contrôle l'autorité et le nom du serveur avec la CA montée.
        Le délai borne l'attente initiale quand PostgreSQL est indisponible ; il
        ne représente pas un délai maximal d'exécution de chaque requête SQL.
        """
        return {
            "connect_timeout": 3,
            "sslmode": self.postgres_sslmode,
            "sslrootcert": str(self.postgres_sslrootcert),
        }


@lru_cache
def get_settings() -> Settings:
    """Réutiliser les réglages validés dans un processus de service.

    Le cache évite de relire les secrets à chaque dépendance ou connexion.
    create_app accepte une injection distincte pour les tests isolés.
    """
    return Settings()
