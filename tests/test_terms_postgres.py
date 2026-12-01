"""Exercer les verrous de publication et d'acceptation sur PostgreSQL dans la pile CI jetable.

La concurrence doit conserver une preuve d'origine unique et ordonner les numéros de
publication. Quand la publication gagne le verrou, l'acceptation de l'ancien texte est
refusée plutôt qu'enregistrée sur une version non présentée au client.
"""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.terms.models import TermsAcceptance, TermsVersion
from crin_serein.terms.schemas import TermsDraftInput
from crin_serein.terms.services import (
    lock_publications,
    publish_draft,
    record_acceptance,
    save_draft,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1", reason="Lancer verify_ci.py"
    ),
]


@pytest.fixture
def terms_case() -> Iterator[tuple[Engine, UUID, list[UUID]]]:
    """Isoler les textes et le compte de chaque course, avec le rôle SQL limité de l'API."""
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    user_id = uuid4()
    document_ids: list[UUID] = []
    with Session(engine) as database:
        database.add(
            User(
                id=user_id,
                email=f"terms-{user_id}@example.com",
                created_at=now_utc(),
                is_active=True,
            )
        )
        database.commit()
    try:
        yield engine, user_id, document_ids
    finally:
        with Session(engine) as database:
            database.execute(delete(User).where(User.id == user_id))
            database.execute(delete(TermsVersion).where(TermsVersion.id.in_(document_ids)))
            database.commit()
        engine.dispose()


def prepare(engine: Engine, document_ids: list[UUID], publish: bool = False) -> UUID:
    """Créer une version propre au scénario, puis la publier uniquement sur demande."""
    with Session(engine) as database:
        draft = save_draft(
            database,
            TermsDraftInput(
                version=f"test-{uuid4().hex}",
                content="Texte fictif pour une course SQL.",
                change_summary="Modification importante.",
                requires_acceptance=True,
            ),
        )
        document_ids.append(draft.id)
        if publish:
            publish_draft(database, draft.id, draft.revision)
        return draft.id


def test_two_acceptances_keep_one_original_proof(
    terms_case: tuple[Engine, UUID, list[UUID]],
) -> None:
    """Deux onglets acceptant simultanément le même texte conservent une seule preuve."""
    engine, user_id, document_ids = terms_case
    document_id = prepare(engine, document_ids, publish=True)

    def accept() -> None:
        """Prendre les verrous dans le même ordre que les routes authentifiées."""
        with Session(engine) as database:
            user = database.scalar(select(User).where(User.id == user_id).with_for_update())
            assert user is not None
            record_acceptance(database, user, document_id, now_utc(), "account")
            database.commit()

    with ThreadPoolExecutor(max_workers=2) as executor:
        tasks = [executor.submit(accept) for _ in range(2)]
        for task in tasks:
            task.result(timeout=15)
    with Session(engine) as database:
        assert (
            database.scalar(
                select(func.count())
                .select_from(TermsAcceptance)
                .where(TermsAcceptance.user_id == user_id)
            )
            == 1
        )


def test_publication_winning_the_lock_rejects_old_text(
    terms_case: tuple[Engine, UUID, list[UUID]],
) -> None:
    """Une publication concurrente ne transforme jamais un clic sur v1 en accord pour v2."""
    engine, user_id, document_ids = terms_case
    old_id = prepare(engine, document_ids, publish=True)
    new_id = prepare(engine, document_ids)
    ready = Event()

    def accept_old() -> int:
        """Attendre le verrou de publication avant de vérifier le texte réellement courant."""
        with Session(engine) as database:
            user = database.scalar(select(User).where(User.id == user_id).with_for_update())
            assert user is not None
            ready.set()
            try:
                record_acceptance(database, user, old_id, now_utc(), "account")
            except HTTPException as error:
                return error.status_code
            database.commit()
            return 200

    with ThreadPoolExecutor(max_workers=1) as executor, Session(engine) as publisher:
        lock_publications(publisher)
        task = executor.submit(accept_old)
        assert ready.wait(timeout=10)
        publish_draft(publisher, new_id, 1)
        assert task.result(timeout=15) == 409
    with Session(engine) as database:
        assert (
            database.scalar(
                select(func.count())
                .select_from(TermsAcceptance)
                .where(TermsAcceptance.user_id == user_id)
            )
            == 0
        )


def test_publications_receive_distinct_ordered_numbers(
    terms_case: tuple[Engine, UUID, list[UUID]],
) -> None:
    """Deux administrateurs ne peuvent attribuer le même rang à des versions différentes."""
    engine, _, document_ids = terms_case
    first_id, second_id = prepare(engine, document_ids), prepare(engine, document_ids)

    def publish(document_id: UUID) -> int:
        """Utiliser le service réel dans une connexion indépendante."""
        with Session(engine) as database:
            document = publish_draft(database, document_id, 1)
            assert document.publication_number is not None
            return document.publication_number

    with ThreadPoolExecutor(max_workers=2) as executor:
        tasks = [executor.submit(publish, document_id) for document_id in (first_id, second_id)]
        numbers = sorted(task.result(timeout=15) for task in tasks)
    assert numbers[1] == numbers[0] + 1
