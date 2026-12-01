"""Chercher chaque mot dans les trois textes d'un soin avant son chargement.

PostgreSQL normalise les accents avec ses fonctions natives, sans extension ni
migration. SQLite utilise le même pliage dans les tests HTTP ; les tests PostgreSQL
exercent séparément la compilation et les fonctions réellement utilisées en production.

Les mots se combinent avec ET, mais chaque mot peut apparaître dans un champ différent
parmi notes, produit et professionnel. Les caractères de motif SQL sont échappés pour
conserver une recherche littérale dans le texte saisi.
"""

from sqlalchemy import and_, or_, true
from sqlalchemy.sql.elements import ColumnElement

from crin_serein.care.models import CareEvent
from crin_serein.core.search import SearchText, normalize_search_text


def care_search_condition(query: str) -> ColumnElement[bool]:
    """Exiger tous les mots, chacun pouvant apparaître dans un champ différent.

    contains échappe les caractères de LIKE : %, _ et / restent du texte littéral.
    Les valeurs recherchées sont des paramètres liés, jamais du SQL construit à partir
    de la saisie. Le filtre complète toujours le contrôle de propriété de la route.
    """
    words = dict.fromkeys(normalize_search_text(query).split())
    fields = [
        SearchText(CareEvent.notes),
        SearchText(CareEvent.product),
        SearchText(CareEvent.professional),
    ]
    return and_(
        true(),
        *(or_(*(field.contains(word, autoescape=True) for field in fields)) for word in words),
    )
