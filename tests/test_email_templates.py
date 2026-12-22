"""Vérifier les liens, l'échappement HTML et la remise MIME des emails de compte.

Le SMTP est remplacé par un mock. Le test HTTP conserve les étapes CSRF et la
planification réelle de la tâche, puis relit les octets MIME effectivement remis.
Les valeurs sont fictives ; aucun compte local ni fournisseur externe n'est utilisé.
Ces contrôles protègent le lien personnel et la version texte pendant l'habillage.

L'analyse MIME contrôle le message remis, pas seulement une chaîne HTML intermédiaire.
Les variantes texte, liens d'action et image CID doivent rester cohérents malgré des
valeurs nécessitant un échappement.
"""

from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
from typing import cast
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from crin_serein.auth.email_templates import EmailAction, EmailContent, render_email
from crin_serein.auth.emails import SmtpEmailSender
from crin_serein.core.config import Settings
from crin_serein.main import create_app
from tests.auth_support import ensure_test_terms, post


class EmailMarkup(HTMLParser):
    """Lire les attributs tels qu'un lecteur HTML, après décodage des entités."""

    def __init__(self) -> None:
        """Isoler les liens, images et balises observés dans un seul message."""
        super().__init__()
        self.links: list[str] = []
        self.images: list[str] = []
        self.tags: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Capturer les destinations réelles, sans exécuter ni charger le balisage."""
        self.tags.add(tag)
        attributes = dict(attrs)
        if tag == "a" and attributes.get("href") is not None:
            self.links.append(cast(str, attributes["href"]))
        if tag == "img" and attributes.get("src") is not None:
            self.images.append(cast(str, attributes["src"]))


def test_html_escapes_content_and_preserves_the_personal_link() -> None:
    """Une valeur ressemblant à du HTML ne doit ni créer une balise ni altérer le lien.

    Le fragment et les paramètres doivent survivre à l'échappement d'attributs.
    Le bouton et son secours ciblent exactement la même URL que la version texte.
    Le logo utilise seulement un CID, ce qui exclut un chargement d'image distante.
    """
    url = "https://app.example.com/verifier-email?source=mail&step=2#token=" + "a" * 43
    content = EmailContent(
        subject='Compte <script>alert("test")</script>',
        heading='Bonjour <img src="https://tracker.example.com/pixel">',
        preview="Une confirmation pour votre compte.",
        paragraphs=('Adresse fictive : <script>alert("test")</script> & "essai".',),
        action=EmailAction('Confirmer "mon adresse"', url),
        expires_in="24 heures",
        notice="Si vous n’avez rien demandé, ignorez ce message <script>.",
    )
    rendered = render_email(content)
    markup = EmailMarkup()
    markup.feed(rendered.html)
    assert "script" not in markup.tags
    assert markup.images == ["cid:logo@crin-serein"]
    assert markup.links == [url, url]
    assert url in rendered.text
    assert content.paragraphs[0] in rendered.text
    assert "valable 24 heures" in rendered.text and "valable 24 heures" in rendered.html


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "https://person:password@app.example.com/connexion",
    ],
)
def test_action_rejects_active_protocols_and_embedded_credentials(url: str) -> None:
    """Refuser une action non web avant de la placer dans un bouton ou un attribut."""
    with pytest.raises(ValueError):
        EmailAction("Ouvrir", url)


def test_registration_delivers_text_html_and_inline_logo(
    settings: Settings, database_engine: Engine
) -> None:
    """Traverser la route et la tâche SMTP, puis relire le message MIME sérialisé.

    L'injection explicite du transport autorise ce test sans réglage SMTP réel.
    L'API doit conserver sa réponse générique, tandis que le destinataire reçoit
    les deux versions et un PNG CID dont la référence correspond au HTML livré.
    """
    with (
        patch("crin_serein.auth.emails.smtplib.SMTP") as transport,
        TestClient(
            create_app(settings, database_engine, SmtpEmailSender(settings)),
            headers={"Origin": settings.public_web_url},
        ) as client,
    ):
        ensure_test_terms(client)
        response = post(client, "/auth/register", {"email": "presentation@example.com"})
    assert response.status_code == 202
    assert set(response.json()) == {"message"}
    smtp = transport.return_value.__enter__.return_value
    smtp.send_message.assert_called_once()
    sent: EmailMessage = smtp.send_message.call_args.args[0]
    # La relecture vérifie aussi l'encodage UTF-8 et les en-têtes transmis, plutôt
    # que de contrôler uniquement des objets Python avant leur passage sur SMTP.
    message = BytesParser(policy=policy.default).parsebytes(sent.as_bytes())
    assert message.get_content_type() == "multipart/alternative"
    text = message.get_body(preferencelist=("plain",))
    html = message.get_body(preferencelist=("html",))
    assert text is not None and html is not None
    assert "Bienvenue chez Crin Serein." in text.get_content()
    assert "Bienvenue chez Crin Serein." in html.get_content()
    markup = EmailMarkup()
    markup.feed(html.get_content())
    assert len(markup.links) == 2 and markup.links[0] == markup.links[1]
    assert markup.links[0].startswith(f"{settings.public_web_url}/verifier-email#token=")
    assert markup.links[0] in text.get_content()
    logo = next(part for part in message.walk() if part.get_content_type() == "image/png")
    assert logo.get_content_disposition() == "inline"
    logo_data = logo.get_payload(decode=True)
    assert isinstance(logo_data, bytes) and logo_data.startswith(b"\x89PNG\r\n\x1a\n")
    assert markup.images == [f"cid:{str(logo['Content-ID'])[1:-1]}"]
