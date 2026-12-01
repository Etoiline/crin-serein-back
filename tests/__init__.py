"""Déclarer le package local de tests pour importer les aides de parcours.

tests.auth_support doit désigner les utilitaires de ce dépôt, même si une
dépendance installée fournit aussi un package appelé tests. Ce fichier ne
prépare aucune ressource ni donnée lors de son import.

Les scénarios partagent leurs fixtures dans conftest.py et leurs parcours de compte dans
auth_support.py. Le marqueur postgres distingue les contrôles du moteur réel des tests
de contrats exécutés avec SQLite.
"""
