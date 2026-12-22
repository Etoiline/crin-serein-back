# Intégrer le carnet à un client

[Retour au README](../README.md) · [Exploitation](exploitation.md) · [Développement](developpement.md)

Les chemins ci-dessous sont ceux de FastAPI. Avec l’installation locale, appeler
`http://127.0.0.1:8001/horses` directement ou `/api/horses` depuis le web.
Le relais retire `/api`. Les schémas et les paramètres précis sont consultables dans
[Swagger UI](http://127.0.0.1:8001/docs) une fois le service démarré.

## Sessions et écritures

1. Lire `GET /auth/csrf`. Conserver le cookie HttpOnly dans le navigateur et le
   `csrf_token` reçu en mémoire. Ce premier échange fonctionne avant la connexion.
2. Envoyer les écritures depuis une origine autorisée avec le cookie,
   `Content-Type: application/json` et `X-CSRF-Token`. Après `POST /auth/login`,
   utiliser la nouvelle session et son jeton.
3. Relire `GET /auth/me` au retour sur l’application. La réponse contient l’utilisateur,
   les échéances de la session et `terms_acceptance_required`. Une session expirée
   ou révoquée oblige à se reconnecter.
4. Si un nouvel accord est nécessaire, afficher le texte avec `GET /terms/current` et
   recueillir l’accord explicite avant `POST /auth/terms/accept`. Le client ne doit
   jamais transformer une simple consultation en acceptation.

L’inscription et la récupération du compte ont des liens distincts. La confirmation
d’inscription vérifie le lien, le mot de passe et la version des CGU dans la même
transaction. Le [diagnostic des inscriptions](exploitation.md#ouverture-des-inscriptions)
permet de distinguer un brouillon d’un transport email désactivé.

Les actions privées permettent le changement du mot de passe et de l'email après
vérification du mot de passe actuel. Le nouvel email exige les preuves des deux
boîtes. Une réussite renouvelle le navigateur courant sans repousser son échéance
absolue, ferme les autres sessions et invalide les anciens liens.

## Chevaux et photos

![Les sept opérations de la section Chevaux dans Swagger UI](images/routes-chevaux.png)

`GET /horses` renvoie `{ items, total, all_total, offset, limit }`, avec 25 fiches
par défaut et 100 au maximum. La recherche `q` dans nom, race et notes et le
filtre `sex` précèdent les compteurs et la limite SQL. Les accents et ligatures
sont normalisés comme dans les soins. `unknown` sélectionne les sexes absents.
`GET /horses/options` lit seulement les identifiants et les noms de tout le carnet
pour les sélecteurs, sans charger les notes ni les dates. Toutes ces lectures
restent limitées au compte connecté.

Une fiche accepte une photo JPEG, PNG ou WebP de **5 Mio et 20 millions de pixels**
au maximum. Pillow corrige l’orientation et réencode l’image en WebP sans métadonnées.
Les créations et modifications acceptent `photo` sous forme d’URL de données en base64.
Omettre ce champ conserve l’image et envoyer `null` la retire. La transaction
enregistre ensemble l’image et les autres champs.

`photo_url` désigne `GET /horses/{id}/photo?v={version}`. Après le contrôle de session
et des CGU, une requête lit les pixels en filtrant par cheval et par responsable.
Les listes, fiches JSON, compteurs et options excluent `photo_data`. La réponse
privée porte `Cache-Control: no-store`. Supprimer la fiche retire également sa photo.

## Modifications et suppressions concurrentes

Le champ `revision` est un UUID. Conserver celui de la ressource présentée au début
de l’édition ou à l’ouverture du dialogue de confirmation. Le remplacer par une valeur
plus récente sans relire la fiche risquerait de masquer une modification concurrente.

| Action | Où envoyer la révision | Réussite |
| --- | --- | --- |
| Modifier avec `PUT` | Champ `revision` dans le JSON | La réponse contient la nouvelle révision. |
| Supprimer avec `DELETE` | En-tête `X-Revision`, sans corps, avec les en-têtes de sécurité | `204` sans corps après le commit. |

Ces règles couvrent les chevaux, soins, rappels individuels et règles générales.
Si la révision manque ou est invalide, le serveur répond `422`. La même instruction
SQL contrôle le responsable, le rattachement au cheval et la révision avant d’écrire.
Si aucune ligne ne correspond, une seconde lecture distingue une ressource absente
ou inaccessible (`404`) d’un conflit (`409`). Les codes `horse_revision_conflict`,
`care_revision_conflict` et `reminder_revision_conflict` invitent à relire l’objet
et à comparer la saisie avant une nouvelle confirmation.

L'ajout d'un soin ou d'un rappel individuel renouvelle la révision du cheval dans
la transaction de création. Le premier `UPDATE` vérifie le responsable et verrouille
la fiche jusqu'au commit. Deux résultats sont possibles en cas de suppression.

- Si le cheval a été supprimé, le `POST` reçoit `404 horse_not_found` avant l'insertion.
- Si l'ajout réussit, le `DELETE` portant l'ancienne révision reçoit
  `409 horse_revision_conflict`. Le nouveau soin ou rappel reste disponible.

La révision protège également le `PUT` de la fiche. Une ancienne saisie doit donc
être relue après un ajout, même si les champs de la fiche et `updated_at` sont
inchangés. Une correction ou un retrait d'un élément existant conserve la révision
du cheval. Une validation refusée, un doublon ou une panne annule aussi le changement
de révision. `INSERT … RETURNING` fournit les valeurs utiles à la réponse avant
la libération du verrou. Le serveur ne confirme la création qu'après le commit.

Ces contrôles réutilisent les colonnes existantes des migrations `0017` et
`0018`. Les [tests de concurrence](../tests/test_deletions_postgres.py) reproduisent
sur PostgreSQL une modification pendant la suppression, deux suppressions simultanées
et les deux ordres d'exécution entre un ajout et la suppression du cheval.

## Soins et dépenses

Le catalogue `GET /care-types` contient huit types de soins. Pour un cheval, utiliser
`/horses/{horse_id}/care-events` pour consulter ou créer, puis ajouter `/{care_id}`
pour lire, modifier ou supprimer un soin. Seule une cure peut avoir une date de fin.
Le serveur refuse les dates de soin futures. Un `PUT` efface les champs facultatifs
omis. L’historique, le catalogue et les erreurs portent `Cache-Control: no-store`.

`GET /care-events` réunit les soins des chevaux du compte. Les deux historiques
retournent `{ items, total, offset, limit }` avec 25 résultats par défaut et 100
au maximum. Le comptage et la pagination interviennent après les filtres.

| Filtre | Effet |
| --- | --- |
| `horse_id`, `care_type_id` | Restreindre l’historique commun à un cheval, à un type ou aux deux. |
| `q` | Rechercher jusqu’à 200 caractères dans les notes, le produit et le professionnel. Chaque mot doit apparaître, sans distinction de casse ou d’accents. |
| `year`, `month` | Année de 1 à 9999, mois de 1 à 12 seulement si l’année est fournie. La date de début classe une cure. |

`GET /care-events/expenses?year=2026` renvoie les douze totaux mensuels de la sélection
complète, le nombre de soins, le nombre de prix renseignés et les années disponibles.
Un prix en euros est une chaîne à deux décimales. `"0.00"` est un prix renseigné.
`null` signifie que le montant est inconnu. Les valeurs négatives ou plus précises
que le centime sont refusées.

## Rappels et calendrier

Un rappel ponctuel est attaché à une date. Une règle **Après le dernier soin**
utilise la date réelle la plus récente pour le cheval et le type choisis, y compris
après correction ou suppression. Avant le premier soin, cette règle reste sans date.
Les durées s’expriment en jours, semaines, mois ou années selon le réglage.

| Portée | Prévisualiser | Enregistrer |
| --- | --- | --- |
| Un cheval | `GET /horses/{horse_id}/care-reminders/preview` | `POST /horses/{horse_id}/care-reminders` |
| Tous les chevaux | `GET /care-reminders/preview` | `POST /care-reminders/automatic` |

Une règle générale s’applique aux chevaux actuels et futurs. Un réglage individuel
du même type a priorité. Le retirer rétablit la règle commune en vigueur.
`GET /care-reminders/general` liste les règles communes. Utiliser `PUT` ou `DELETE`
sur `/care-reminders/general/{id}` pour changer ou retirer une règle. Un doublon
à la création reçoit `409 general_reminder_already_configured`.

Les échéances héritées portent la révision de leur règle générale. Un soin qui
recalcule une échéance laisse la révision du réglage intacte.
Une règle générale appartient au compte. Pour la créer, `FOR KEY SHARE` garantit
la présence d'au moins un cheval jusqu'au commit, sans renouveler sa révision.
Si le dernier cheval a déjà été supprimé, la création reçoit `422` sur `horse_id`.
Une règle déjà créée reste applicable aux futurs chevaux.

La consultation des rappels est paginée en SQL. `/care-reminders` retourne
`{ items, total, offset, limit }`, avec 25 résultats par défaut et 100 au maximum.
Le calcul de date et les priorités précèdent la pagination. `due_date` filtre
une journée et `undated=true` les règles sans date. `/care-reminders/calendar`
résume le seul `month=AAAA-MM` demandé. Après les contrôles d'accès et de filtres,
une seule instruction SQL fournit les compteurs complets, au plus deux aperçus par
jour et le total sans date, y compris pour un mois vide. Elle écarte les rappels
ponctuels hors du mois avant de réunir les règles et partage le calcul du dernier
soin entre les rappels spécifiques et hérités. Les calculs restent cohérents avec
les aperçus Python aux fins de mois et aux bornes calendaires.

Le calendrier fournit un résumé. Pour accéder à toutes les échéances d’une journée,
utiliser la liste paginée avec `due_date`. Le calendrier n’envoie pas de notification.

## Export et fermeture du compte

`GET /auth/account-data` fournit le récapitulatif du compte.
`POST /auth/data-export` prépare après contrôle du mot de passe une archive ZIP
contenant les données JSON et CSV ainsi que les photos dans `photos/{id}.webp`.
Les [limites de l’export](exploitation.md#ressources-des-exports-volumineux)
décrivent les délais, les plafonds et les erreurs récupérables.

`POST /auth/account-deletion` ferme les accès immédiatement après confirmation.
Le support peut annuler la suppression en attente depuis l’administration.
Une réactivation ne rouvre pas les anciennes sessions.
