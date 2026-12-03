"""Regrouper les mécanismes et parcours de compte derrière les contrats HTTP.

registration_services, session_services et recovery_services coordonnent les parcours
publics et leurs transactions. services fournit les primitives communes de session,
preuve et quota ; dependencies contrôle les prérequis HTTP. models et schemas séparent
le stockage des données acceptées ou exposées, et security porte la cryptographie.

notifications compose et planifie les messages, email_templates leur applique le gabarit
et emails assure la remise. Les coordonnées privées, l'export et la suppression différée
gardent leurs modules spécialisés. Toutes les ressources restent injectables en test.
"""
