"""Composer les emails transactionnels de Crin Serein en texte et en HTML.

Les routes décrivent le contenu et l'action ; ce module applique le même habillage
à tous les parcours. Chaque valeur variable est échappée avant insertion dans le
gabarit HTML. Le logo utilise un identifiant CID, sans image distante ni suivi.
Les durées et les liens proviennent toujours des réglages validés de l'API.

Le contenu métier est indépendant du transport SMTP : une même composition fournit la
version texte et la version HTML. Modifier l'habillage ne doit changer ni la destination
de l'action ni la durée de validité annoncée pour sa preuve.
"""

from dataclasses import dataclass
from functools import lru_cache
from html import escape
from importlib.resources import files
from string import Template
from urllib.parse import urlsplit


@dataclass(frozen=True, repr=False)
class EmailAction:
    """Porter le bouton et son lien sans exposer un éventuel secret dans repr.

    Les appelants construisent le lien avec public_web_url. Ce dernier contrôle
    refuse un protocole actif ou des identifiants intégrés avant tout rendu HTML ;
    il ne remplace pas la validation de l'origine canonique dans Settings.
    """

    label: str
    url: str

    def __post_init__(self) -> None:
        """Limiter les actions à un lien web, en conservant son fragment personnel."""
        parsed = urlsplit(self.url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("L'action email exige une URL HTTP ou HTTPS sans identifiants.")


@dataclass(frozen=True, repr=False)
class EmailContent:
    """Décrire le message sans HTML fourni par une route ni données journalisées.

    preview est le court aperçu de boîte de réception. notice conserve les
    consignes de sécurité ; expires_in est réservé aux liens à usage unique.
    Les notifications sans secret peuvent également proposer une action web.
    """

    subject: str
    heading: str
    preview: str
    paragraphs: tuple[str, ...]
    notice: str
    action: EmailAction | None = None
    expires_in: str | None = None
    # Les demandes de fermeture peuvent recevoir leur réponse au support suivi.
    reply_to: str | None = None


@dataclass(frozen=True, repr=False)
class RenderedEmail:
    """Garder les deux représentations du même contenu, seulement en mémoire."""

    text: str
    html: str


@lru_cache(maxsize=1)
def _html_template() -> Template:
    """Charger une fois le gabarit livré avec le code, sans chemin externe."""
    source = files("crin_serein.auth").joinpath("assets/email.html").read_text(encoding="utf-8")
    return Template(source)


def render_email(content: EmailContent, logo_cid: str = "logo@crin-serein") -> RenderedEmail:
    """Construire deux versions équivalentes et préserver exactement le lien d'action.

    Les seuls fragments HTML sont créés ici. Les chaînes métier, adresses, libellés
    et attributs passent par escape ; un email ressemblant à du balisage reste du
    texte. La version texte contient le lien complet et toutes les consignes utiles.
    L'aperçu HTML masqué n'inclut aucun jeton ni coordonnées personnelles.
    """
    paragraphs = "".join(
        '<p style="margin:0 0 18px;color:#263c32;font-size:16px;line-height:26px;'
        'overflow-wrap:anywhere;word-break:break-word;">'
        f"{escape(paragraph)}</p>"
        for paragraph in content.paragraphs
    )
    text_parts = ["Crin Serein", content.heading, *content.paragraphs]
    action = ""
    if content.action is not None:
        label = escape(content.action.label)
        url = escape(content.action.url, quote=True)
        # Le bouton repose sur une table et des styles inline, sans script,
        # formulaire ni CSS distant. Son lien de secours reste lisible et copiable.
        action = (
            '<table role="presentation" border="0" cellpadding="0" cellspacing="0" '
            'style="margin:8px 0 24px;"><tr>'
            '<td bgcolor="#315949" style="border-radius:10px;mso-padding-alt:16px 24px;">'
            f'<a href="{url}" style="display:inline-block;padding:16px 24px;'
            "border:1px solid #315949;border-radius:10px;color:#ffffff;"
            'font-size:16px;font-weight:600;text-decoration:none;line-height:22px;">'
            f"{label}</a></td></tr></table>"
            '<p style="margin:0 0 8px;color:#637064;font-size:12px;line-height:20px;">'
            "Si le bouton ne fonctionne pas, copiez ce lien dans votre navigateur :</p>"
            '<p style="margin:0 0 24px;font-size:12px;line-height:20px;'
            f'word-break:break-all;overflow-wrap:anywhere;"><a href="{url}" '
            f'style="color:#315949;text-decoration:underline;">{url}</a></p>'
        )
        text_parts.append(f"{content.action.label} :\n{content.action.url}")
    expiry = ""
    if content.expires_in is not None:
        expiry_text = f"Lien personnel à usage unique, valable {content.expires_in}."
        text_parts.append(expiry_text)
        expiry = (
            '<p style="margin:0 0 20px;color:#315949;font-size:13px;'
            f'font-weight:600;line-height:21px;">{escape(expiry_text)}</p>'
        )
    text_parts.extend([content.notice, "Crin Serein — Le suivi, en toute sérénité."])
    html = _html_template().substitute(
        subject=escape(content.subject),
        heading=escape(content.heading),
        preview=escape(content.preview),
        paragraphs=paragraphs,
        action=action,
        expiry=expiry,
        notice=escape(content.notice),
        logo_cid=escape(logo_cid, quote=True),
    )
    return RenderedEmail(text="\n\n".join(text_parts) + "\n", html=html)
