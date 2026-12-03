"""Fournir la configuration et les protections transversales du backend.

config valide les paramètres, middleware installe les protections HTTP et errors rend
les refus publics sans données sensibles. http borne la lecture des corps et http_paths
partage leur classement ; search normalise les recherches SQL des domaines. Ce package
ne possède pas les données métier ni les transactions des parcours d'authentification.
"""
