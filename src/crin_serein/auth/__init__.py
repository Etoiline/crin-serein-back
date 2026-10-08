"""Regrouper les mécanismes d'authentification indépendants des routes HTTP.

models décrit les tables ; schemas définit les contrats publics ; security porte
la cryptographie ; services gère les transitions en base ; dependencies contrôle
les requêtes ; emails isole le transport. Les parcours HTTP sont dans api/auth.py.
"""
