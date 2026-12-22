# Signaler une vulnérabilité dans l’API

<!-- Cette page apparaît aussi au-dessus du formulaire GitHub. Garder les
     consignes autonomes, sans adresse personnelle ni lien vers un dépôt privé.
     GitHub active les signalements dans les réglages du dépôt, indépendamment
     de la présence de ce fichier et du formulaire. -->

**Ne publiez aucun détail dans une issue, une discussion ou une pull request.**
Sur le dépôt GitHub d’origine du projet, ouvrez **Security and quality**,
puis **Advisories** si nécessaire. Cliquez sur **Report a vulnerability**.
Envoyez le [rapport privé](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately)
et poursuivez les échanges dans ce rapport.

Si le bouton est absent, utilisez un canal privé déjà convenu avec l’équipe.
À défaut, si les issues sont ouvertes, demandez uniquement « Quel canal privé
utiliser pour joindre l’équipe de sécurité ? ». Attendez sa réponse avant de
transmettre le moindre détail, y compris le nom du composant concerné.

## Périmètre

Ce dépôt couvre FastAPI, les sessions, les autorisations, les données du carnet,
les photos, les exports et la configuration serveur. Si le problème touche aussi
l’interface web, indiquez-le dans le même rapport. Un seul signalement suffit.

Les identifiants de démonstration sont publics et le carnet de démo est partagé.
Un accès à des données réelles ou à des fonctions d’administration depuis la
démo doit être signalé.

## Préparer le rapport

Décrivez ce que vous avez constaté sans poursuivre des essais sur le site en
ligne. Pour reproduire le problème, utilisez une installation locale que vous
contrôlez et des données fictives. Si des données d’autrui apparaissent,
arrêtez les essais sans les copier. Indiquez dans le formulaire les éléments
que vous connaissez.

- Un résumé et les conséquences possibles pour les personnes concernées.
- La version de l’API ou le commit concerné, le mode de déploiement et le rôle du compte.
- La méthode HTTP et le chemin de la route avec des identifiants fictifs, le code
  de réponse et l’écart entre le résultat attendu et le résultat observé.
- Les étapes minimales pour reproduire le problème en local, si cela est possible
  sans risque. Sinon, décrivez simplement les circonstances de la découverte.

Même dans un rapport privé, retirez les éléments suivants avant l’envoi.

- les mots de passe, cookies, jetons CSRF, clés et liens reçus par email,
- les fichiers `.env`, certificats privés, URL de connexion et sauvegardes SQL,
- les journaux bruts, exports de compte, photos et coordonnées des utilisateurs.

## Si un secret est exposé

N’utilisez pas le secret. Indiquez uniquement sa nature et son emplacement
(fichier, ligne ou commit). Si vous en avez la gestion, [révoquez-le ou
remplacez-le](https://docs.github.com/en/code-security/tutorials/remediate-leaked-secrets/remediating-a-leaked-secret)
sans attendre la réponse au rapport. Supprimer le texte dans un nouveau
commit laisse les anciennes versions accessibles.

## Suivi

Utilisez le fil privé pour les précisions et la vérification du correctif.
Convenez avec l’équipe du moment et du contenu d’une éventuelle publication.
Ne publiez pas de correctif révélant la faille pendant son examen.
