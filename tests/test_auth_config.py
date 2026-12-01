"""Vérifier les refus de configuration et l'usage du transport email isolé.

Les valeurs sont fictives et SMTP est remplacé par un mock. Les scénarios couvrent
les origines, durées, modes email et cookies incompatibles, puis le contexte TLS
réellement transmis au transport et le masquage de ses erreurs dans les logs.

La validation est exercée avant toute connexion au fournisseur. Les erreurs de
configuration et les erreurs SMTP ont des responsabilités différentes : les premières
empêchent le démarrage, les secondes restent des refus contrôlés sans fuite de secret.
"""

import smtplib
import ssl
from unittest.mock import patch

import pytest
from pydantic import SecretStr, ValidationError

from crin_serein.auth.email_templates import EmailContent
from crin_serein.auth.emails import SmtpEmailSender, deliver_email
from crin_serein.core.config import Settings


@pytest.mark.parametrize(
    "values",
    [
        {"environment": "production"},
        {
            "public_web_url": "https://app.example.com",
            "allowed_web_origins": ["https://app.example.com"],
            "auth_cookie_secure": False,
        },
        {"allowed_web_origins": ["*"]},
        {"public_web_url": "https://app.example.com/redirect"},
        {"public_web_url": "http://example.com"},
        {"public_web_url": "https://app.example.com", "allowed_web_origins": []},
        {"email_mode": "local", "smtp_host": "real-smtp.example.com"},
        {"email_mode": "smtp"},
        {"auth_idle_seconds": 999999},
    ],
)
def test_unsafe_auth_configuration_is_rejected(
    settings: Settings, values: dict[str, object]
) -> None:
    """Repartir de réglages valides puis vérifier chaque incohérence séparément.

    Chaque cas remplace seulement les paramètres utiles ; une ValidationError
    doit empêcher le démarrage, sans ouvrir de connexion ou créer une application.
    """
    arguments = settings.model_dump()
    arguments.update(values)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **arguments)


def test_production_smtp_uses_verified_tls(settings: Settings) -> None:
    """Inspecter le contexte TLS et les appels du transport en configuration réelle.

    Le mode production exige une origine HTTPS et un cookie Secure. Le mock évite
    toute connexion ; son contexte STARTTLS doit contrôler le certificat et le
    nom d'hôte, et les identifiants attendus sont transmis au login SMTP.
    """
    values = settings.model_dump()
    values.update(
        environment="production",
        public_web_url="https://app.example.com",
        allowed_web_origins=["https://app.example.com"],
        auth_cookie_secure=True,
        email_mode="smtp",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="test",
        smtp_password=SecretStr("test-only-secret"),
        account_support_email="support@crin-serein.fr",
    )
    configuration = Settings(_env_file=None, **values)
    assert configuration.auth_cookie_name.startswith("__Host-")
    with patch("crin_serein.auth.emails.smtplib.SMTP") as transport:
        SmtpEmailSender(configuration).send(
            "nobody@example.com",
            EmailContent("Test", "Test", "Aperçu", ("Test sans envoi réel",), "Rappel de test."),
        )
    smtp = transport.return_value.__enter__.return_value
    context = smtp.starttls.call_args.kwargs["context"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    smtp.login.assert_called_once_with("test", "test-only-secret")
    smtp.send_message.assert_called_once()


def test_failed_delivery_does_not_log_recipient_or_token(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """Simuler une erreur SMTP contenant volontairement une adresse et un secret.

    caplog observe le texte réellement journalisé. Un signal d'échec doit rester
    présent, tandis que les détails sensibles du fournisseur doivent être absents.
    """
    with patch(
        "crin_serein.auth.emails.smtplib.SMTP",
        side_effect=smtplib.SMTPException("private-token recipient@example.com"),
    ):
        deliver_email(
            SmtpEmailSender(settings),
            "recipient@example.com",
            EmailContent("Test", "Test", "Aperçu", ("private-token",), "Rappel de test."),
        )
    assert "Échec de remise" in caplog.text
    assert "recipient@example.com" not in caplog.text and "private-token" not in caplog.text
