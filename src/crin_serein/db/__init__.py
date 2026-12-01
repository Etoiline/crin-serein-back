"""Accès commun à PostgreSQL et base des futurs modèles métier.

base porte le registre déclaratif ; session construit les moteurs et les dépendances de
requête. La création du schéma appartient à Alembic, tandis que les routes déterminent
le moment où leurs écritures deviennent définitives.
"""
