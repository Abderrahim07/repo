# Intégration « Communication CAN » dans la plateforme vECU

Parcours du testeur, en 3 clics :

1. **Déposer le DBC, ou importer directement une KMatrix (.xlsx).** Avec un DBC, la plateforme génère la **KMatrix**. Avec une KMatrix, elle la contrôle et l'utilise telle quelle.
2. **KMatrix.** Le testeur peut la télécharger en Excel ou cliquer sur **« Visualiser la KMatrix »** pour voir le tableau dans la page (recherche par signal ou message, filtre par émetteur).
3. **« Générer le dashboard ».** La plateforme simule la communication à partir de la KMatrix et affiche le dashboard (compteurs émis/reçus, trames découpées en signaux, recherche de signal). Il couvre tous les messages ou une sélection.

```
 SPA (can-panel.js)                       API Gateway /prod (Cognito)          AWS
 1 Déposer DBC ── POST /can/upload-url ──► vecu-can-model ──► URL présignée ──► S3 can/input.dbc
               ── POST /can/parse ───────► vecu-can-model ──► DBC → Excel → KMatrix.xlsx
                                                              + kmatrix_preview.json (tableau à afficher)
 2 KMatrix     ── GET  /can/kmatrix ─────► vecu-can-model ──► URLs présignées (Excel + aperçu JSON)
                  « Télécharger »  = lien vers KMatrix.xlsx
                  « Visualiser »   = tableau construit à partir de kmatrix_preview.json
 3 Dashboard   ── POST /can/dashboard ───► vecu-can-sim   ──► KMatrix → simulation émulée → dashboard.html (S3)
                  <iframe src="dashboard_url">               └► vecu-projects : can_status = DASHBOARD_READY
```

À la réouverture du projet, le panneau appelle `GET /can/kmatrix` et `GET /can/dashboard` et reprend là où le testeur s'était arrêté.

Le parcours avancé (choix du DUT, scénario, mode firmware) reste disponible dans `frontend/can-panel-avance.js`, via `window.VecuCanAvance.mount(...)`, avec les routes `/scenario`, `/simulate` et `/runs`.

## Importer une KMatrix directement

Le champ de l'étape 1 accepte `.dbc` / `.txt` ou `.xlsx`. Le panneau envoie `kind` (`dbc` ou `kmatrix`) à `upload-url`, puis `source` à `parse`.

| Étape | DBC | KMatrix importée |
|---|---|---|
| Fichier déposé dans S3 | `can/input.dbc` | `can/input_kmatrix.xlsx` |
| `parse` | DBC → Excel → KMatrix | contrôle avec `kmatrix_loader` (même lecteur que la simulation), puis copie vers `can/model/KMatrix.xlsx` |
| Aperçu, modèle, catalogue, dashboard | identiques | identiques (ils lisent `model/KMatrix.xlsx`) |
| `can_source` (`vecu-projects`) | `DBC` | `KMATRIX` |

Sans `source`, `parse` prend le fichier déposé en dernier. Refus en `400` : fichier qui n'est pas un classeur Excel, feuille `KMatrix` absente, colonnes obligatoires manquantes (`Message Name`, `Message ID (hex)`, `Signal Name`, `Start Bit`, `Length [bit]`, `Factor`, `Offset`), aucun message, aucun nœud, nœud DUT inconnu. Avertissements (`warnings[]`) : aucune protection E2E, aucun cycle renseigné, message sans signal.
La simulation avancée (`/simulate`, mode firmware compris) lit la KMatrix normalisée quand `can_source = KMATRIX`. Aucune modification Terraform : les droits S3 couvrent déjà `projects/*/can/*`.

## Contenu du kit

| Fichier | Rôle |
|---|---|
| `lambdas/common.py` | Fonctions partagées : convention des clés S3, accès DynamoDB, contrôle d'équipe, CORS |
| `lambdas/vecu_can_model/handler.py` | Dépôt du DBC, génération de la KMatrix et de son aperçu, catalogue des signaux, validation du scénario |
| `lambdas/vecu_can_sim/handler.py` | Génération du dashboard à partir de la KMatrix, simulation avancée (Lambda ou ECS), historique |
| `ecs/can_sim/` | Conteneur Fargate pour le mode firmware (`Dockerfile`, `entrypoint.py`) |
| `terraform/can.tf` | 2 Lambdas, rôles IAM limités au strict nécessaire, 11 routes API, ECR et définition de tâche ECS (optionnels) |
| `frontend/can-panel.js` / `.css` | Panneau simple en 3 étapes : DBC → KMatrix → Dashboard |
| `frontend/can-panel-avance.js` / `.css` | Ancien panneau en 5 étapes (DUT, scénario, firmware) |
| `build_lambdas.sh` | Construit les zips Lambda et le contexte Docker à partir de `vecu_restbus/` |

## Où le placer dans les écrans

| Écran existant | Ajout |
|---|---|
| **Test Configuration** | Étapes 1 et 2 du panneau : dépôt du DBC, puis KMatrix (téléchargement et visualisation) |
| **Execution** | Étape 3 : génération et affichage du dashboard |

Un seul appel à `VecuCan.mount` affiche les 3 étapes. Pour les répartir sur deux écrans, masquez `#vcan-s3` sur le premier écran et `#vcan-s1`/`#vcan-s2` sur le second.

## Déploiement, étape par étape

**1. Construire**
```bash
./build_lambdas.sh ../vecu_restbus        # build/vecu_can_model.zip, build/vecu_can_sim.zip, build/ecs/
```

**2. Récupérer les identifiants de l'API existante**
```bash
aws apigateway get-rest-apis --region eu-west-3 --query "items[].{id:id,name:name}"     # -> e9rne0vrik
aws apigateway get-resources --rest-api-id e9rne0vrik --region eu-west-3 \
    --query "items[?path=='/projects/{id}'].id"                                         # -> can_project_id_resource_id
aws apigateway get-authorizers --rest-api-id e9rne0vrik --region eu-west-3 --query "items[].{id:id,name:name}"
```

**3. Autoriser le dépôt direct du DBC depuis le navigateur** (CORS du bucket, à ajouter dans `s3.tf`)
```hcl
resource "aws_s3_bucket_cors_configuration" "results" {
  bucket = "vecu-results-535534157017"
  cors_rule {
    allowed_methods = ["POST", "GET"]
    allowed_origins = ["https://<origine-de-la-SPA>"]
    allowed_headers = ["*"]
  }
}
```
Si le bucket a déjà une règle CORS, ajoutez `POST` à cette règle au lieu d'en créer une seconde.

**4. Appliquer le Terraform**
```bash
cp can.tf <dossier-terraform>/
terraform apply -var can_rest_api_id=e9rne0vrik -var can_project_id_resource_id=<id> \
                -var can_authorizer_id=<id> -var can_build_dir=<chemin>/build
```
`can.tf` crée aussi un **déploiement API Gateway** (`aws_api_gateway_deployment.can`) : sans redéploiement, les nouvelles routes n'existent pas sur `/prod`. Si le stage `prod` est géré ailleurs, rattachez-le à ce déploiement.

**5. Insérer le panneau dans la SPA**
```html
<link rel="stylesheet" href="can-panel.css">
<div id="can-panel"></div>
<script src="can-panel.js"></script>
<script>
  VecuCan.mount(document.getElementById('can-panel'), {
    apiBase: 'https://e9rne0vrik.execute-api.eu-west-3.amazonaws.com/prod',
    projectId: currentProject.project_id,      // même champ que le reste de la SPA
    getToken: () => idToken                    // jeton Cognito déjà utilisé pour les autres appels
  });
</script>
```

**6. Vérifier sans l'interface**
```bash
T=<IdToken Cognito>; A=https://e9rne0vrik.execute-api.eu-west-3.amazonaws.com/prod/projects/<id>/can
aws s3 cp CAN_transmission.txt s3://vecu-results-535534157017/projects/<id>/can/input.dbc
curl -s -X POST -H "Authorization: $T" -d '{}' $A/parse | jq '{summary,kmatrix_url}'
curl -s -H "Authorization: $T" $A/kmatrix | jq .
curl -s -X POST -H "Authorization: $T" -d '{"duration_s":5}' $A/dashboard | jq '{messages,frames,dashboard_url}'
curl -s -X POST -H "Authorization: $T" -d '{"messages":["LWI_01","ESP_21"]}' $A/dashboard | jq .dashboard_url
```

## Contrat de l'API

| Route | Corps / réponse |
|---|---|
| `POST /projects/{id}/can/upload-url` | → `{upload:{url, fields}, key, max_mb}` (dépôt multipart vers S3, 20 Mo maximum) |
| `POST /projects/{id}/can/parse` | `{dut?}` → `{summary, nodes, messages[], warnings[], kmatrix_url, kmatrix_preview_url, checks[]}` (500 si la KMatrix ne peut pas être générée) |
| `GET  /projects/{id}/can/kmatrix` | → `{kmatrix_url, kmatrix_preview_url, summary}` ou `404` si aucun DBC n'a été déposé |
| `POST /projects/{id}/can/dashboard` | `{messages?[], duration_s? (1-60, 5 par défaut), title?}` → `{dashboard_id, dashboard_url, messages, frames, duration_s, busload}` |
| `GET  /projects/{id}/can/dashboard` | → dernier dashboard généré (`404` s'il n'y en a pas) |
| `GET  /projects/{id}/can/model` | → `{summary, catalog_url, kmatrix_url}` |
| `PUT  /projects/{id}/can/scenario` | scénario JSON → `{saved, steps}` ou `400 {details[]}` (signaux inconnus ou ambigus, temps hors durée, défaut inconnu) |
| `GET  /projects/{id}/can/scenario` | → scénario enregistré |
| `POST /projects/{id}/can/simulate` | `{mode, dut, messages[], scenario?, duration_s?, title?}` → `200` (émulé, terminé) ou `202 {run_id, state:"RUNNING"}` (firmware) |
| `GET  /projects/{id}/can/runs` | → 50 dernières exécutions `{run_id, state, verdict, mode}` |
| `GET  /projects/{id}/can/runs/{run}` | → `{state, verdict, frames, viewer_url, trace_url, signals_url, summary_url, firmware_log_url}` |

Toutes les routes passent par l'autorisateur Cognito. La Lambda vérifie en plus que le projet existe (`404`) et appartient à l'équipe de l'utilisateur (`403`, attribut `custom:team_id`).

## Ce qui est stocké

```
s3://vecu-results-535534157017/projects/{id}/can/
  input.dbc                          fichier déposé par le testeur
  model/communication_model.json     ce que la plateforme a compris (nœuds, messages, cycles, E2E…)
  model/catalog.json                 signaux pour l'autocomplétion du scénario
  model/KMatrix.xlsx                 KMatrix téléchargeable
  model/kmatrix_preview.json         aperçu de la KMatrix (bouton « Visualiser »)
  dashboards/{did}/dashboard.html    dashboard généré (+ info.json)
  scenario.json
  runs/{run_id}/request.json · status.json · communication.html · summary.json · trace.asc · signals.csv · events.json · firmware.log
```
Dans `vecu-projects`, ces attributs sont ajoutés à l'élément du projet : `can_network`, `can_nodes`, `can_dut`, `can_messages`, `can_signals`, `can_status` (MODEL_READY / DASHBOARD_READY / RUNNING / DONE / FAILED), `can_last_dashboard`, `can_last_run` et `can_verdict`.

## Mode firmware : ce qu'il reste à brancher

Le conteneur lance le firmware compilé et échange avec lui **une ligne JSON par trame** sur stdin/stdout. Vos firmwares ont déjà une interface par pipe, mais elle transporte d'autres données (images caméra, vitesse…). Il faut donc un **petit adaptateur dans le stub RTE** (`firmware_can_wrapper`) qui fait la traduction :

```
boucle :
  lire une ligne de stdin
    {"id":134,"data":"…"}  -> décoder les signaux reçus, les écrire dans les entrées RTE (Com_ReceiveSignal)
    {"tick":t}             -> exécuter les tâches cycliques jusqu'à t
                              pour chaque trame émise par l'ECU : écrire {"t":…,"id":…,"data":"…"} sur stdout
                              écrire {"tock":t}
```

`vecu_restbus/examples/fake_firmware.py` est un modèle qui fonctionne : il respecte ce contrat et sert de référence de test. Avec lui, le CRC faux qu'il injecte volontairement est bien détecté, ce qui donne un verdict FAIL.

## Testé dans le bac à sable (AWS simulé avec moto)

| Cas | Résultat |
|---|---|
| Parse sans DBC / projet inconnu / autre équipe | 400 / 404 / 403 |
| Parse du DBC FASCANFD2 (236 messages, 4 508 signaux) + KMatrix | 200, KMatrix générée, aperçu de 4 508 signaux, 41 contrôles |
| `GET /kmatrix` avant le dépôt / après le dépôt | 404 / 200 |
| Dashboard avec 3 messages sélectionnés | 200, 850 trames affichées, charge du bus 42,3 % |
| Dashboard avec tous les messages | 200, 236 messages, 10 590 trames, page de 1,27 Mo en `text/html` |
| Dashboard avec une durée invalide | 400 |
| Panneau dans Chromium (API simulée) : dépôt → Visualiser → recherche → sélection → dashboard dans l'iframe | Aucune erreur JavaScript |
| Scénario avec faute de frappe, temps hors durée, défaut inconnu | 400 avec 3 messages précis |
| Scénario de démo (14 étapes) | 200 |
| Simulation émulée, 6 messages affichés | 200, DONE, PASS, 7 fichiers dans S3, page en `text/html` |
| Mode firmware sans ECS configuré / durée trop longue en émulé | 501 / 400 explicite |
| Chaîne du conteneur avec le faux firmware | DONE, 1 737 trames reçues du DUT, CRC faux détecté → FAIL |

Le Terraform a été vérifié syntaxiquement mais **pas appliqué**. Les identifiants de l'API et de l'autorisateur doivent être fournis, et le comportement réel sous la permissions boundary Capgemini reste à vérifier au premier `apply`.

## À savoir

- **Le filtre de messages ne concerne que l'affichage** : tout le réseau est toujours simulé. Le nœud testé reçoit donc tous ses messages et ne déclenche pas de timeouts parasites.
- **Un signal qui existe dans plusieurs messages** (par exemple `GE_Fahrstufe` dans `Getriebe_11` et `Gateway_73`) doit être écrit `Message.Signal`. Le scénario est refusé à l'enregistrement sinon.
- **La page de visualisation** charge ses polices depuis Google Fonts. Sur un réseau qui bloque ce domaine, elle utilise des polices de repli sans que rien ne casse.
- **L'algorithme CRC E2E VW** et **SecOC** (messages `*_Auth`) gardent les mêmes limites que celles décrites dans le README de `vecu_restbus`.
