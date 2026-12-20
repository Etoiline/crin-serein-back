"""Routes HTTP du socle technique.

Chaque module expose un routeur assemblé par main.create_app. Cette couche relie les
dépendances de sécurité, les contrats Pydantic et les services métier ; elle porte aussi
les limites de transaction visibles par le client.
"""

from typing import Annotated
from uuid import UUID

from fastapi import Header

# La confirmation porte sur la version présentée au responsable. Rendre cet en-tête
# obligatoire sur les quatre DELETE évite d'effacer la version courante par défaut
# lorsqu'un ancien client envoie seulement l'identifiant et le jeton CSRF.
DeleteRevision = Annotated[
    UUID,
    Header(alias="X-Revision", description="Révision UUID affichée lors de la confirmation."),
]
