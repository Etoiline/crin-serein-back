"""Routes HTTP du socle technique.

Chaque module expose un routeur assemblé par main.create_app. Cette couche relie les
dépendances de sécurité, les contrats Pydantic et les services métier ; elle porte aussi
les limites de transaction visibles par le client.
"""
