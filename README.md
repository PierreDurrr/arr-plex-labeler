# arr-plex-labeler

Service léger en Python/Flask qui synchronise automatiquement les tags **Radarr** et **Sonarr** en labels **Plex**, en temps réel via webhooks, par tâche planifiée persistante ou depuis une Web UI optionnelle.

## Fonctionnalités

- **Temps réel via webhooks** : réagit aux imports/mises à niveau (`Download`) de Radarr et Sonarr.
- **Correspondance fiable par GUID** : associe les médias via `tmdb://` (films) et `tvdb://` (séries), sans dépendre des titres.
- **Faible charge sur Plex** :
  - Lookup direct par GUID (`getGuid`) sur webhook, sans scanner toute la bibliothèque.
  - Synchronisation complète optimisée par tag plutôt que par média.
  - Déduplication des tâches simultanées (absorbe les rafales de webhooks lors de l'import d'une saison complète Sonarr).
  - Boucle de *retry* automatique pour laisser à Plex le temps d'indexer les nouveaux fichiers.
- **Ciblage précis** :
  - Filtrage des **tags** gérés (ne supprime jamais les labels Plex posés manuellement hors de la liste gérée ; mode *ajout seul* si aucun tag n'est sélectionné).
  - Filtrage des **bibliothèques Plex** (`PLEX_LIBRARIES` ou sélection dans l'UI) pour exclure certaines bibliothèques (ex. 4K, Documentaires, etc.).
  - Synchronisation manuelle globale ou ciblée (**Radarr** ou **Sonarr** uniquement).
- **Planification résistante aux redémarrages** :
  - L'horodatage de la dernière synchronisation complète (`last_sync_ts`) est stocké dans `config.json` afin que le cycle ne reparte pas à zéro après un redémarrage du conteneur.
  - Option de synchronisation automatique au démarrage (`SYNC_ON_STARTUP`).
  - Cooldown intégré de 15 minutes avant une nouvelle tentative en cas d'échec temporaire.
- **Web UI optionnelle** (`ENABLE_UI=true`) :
  - Sélection visuelle des tags Radarr/Sonarr (avec compteurs et présence dans Plex) et des bibliothèques Plex.
  - Sauvegarde à chaud dans `config.json` sans redémarrer le conteneur.
  - Synchronisation manuelle ciblée (**Tout**, **Radarr**, **Sonarr**) combinable avec un mode simulation (**Dry-Run**).
  - Pastilles de statut (Plex, Radarr, Sonarr) et console de logs en temps réel.

---

## Structure du projet

```text
arr-plex-labeler/
├── app.py
├── Dockerfile
├── requirements.txt
├── docker-compose.yml
└── config/
    └── config.json      # créé automatiquement lors de la première sauvegarde ou sync
```

---

## Déploiement Docker

### `docker-compose.yml`

```yaml
services:
  arr-plex-labeler:
    build: .
    container_name: arr-plex-labeler
    restart: unless-stopped
    ports:
      - "5026:5000"
    volumes:
      - ./config:/config
    environment:
      TZ: "Europe/Paris"

      # ── Plex ──────────────────────────────────────────────────────────────
      PLEX_URL: "[http://10.0.0.55:32400](http://10.0.0.55:32400)"
      PLEX_TOKEN: "VOTRE_TOKEN_PLEX"

      # ── Radarr (laisser vide si non utilisé) ──────────────────────────────
      RADARR_URL: "[http://10.0.0.150:7879](http://10.0.0.150:7879)"
      RADARR_API_KEY: "VOTRE_CLE_API_RADARR"

      # ── Sonarr (laisser vide si non utilisé) ──────────────────────────────
      SONARR_URL: "[http://10.0.0.150:8990](http://10.0.0.150:8990)"
      SONARR_API_KEY: "VOTRE_CLE_API_SONARR"

      # ── Web UI & Configuration ────────────────────────────────────────────
      ENABLE_UI: "true"
      CONFIG_PATH: "/config/config.json"

      # Valeurs initiales (utilisées uniquement tant que config.json n'existe pas)
      ALLOWED_TAGS: "tag1, tag2"
      PLEX_LIBRARIES: ""
      REMOVE_UNMATCHED: "true"
      SYNC_INTERVAL_HOURS: "24"
      SYNC_ON_STARTUP: "false"
```

### Lancement

```bash
docker compose up -d --build
```

La Web UI est accessible sur `http://<ip-du-serveur>:5026`.

> **Important (Gunicorn)** : le `Dockerfile` lance Gunicorn avec `--workers 1 --threads 4`. Ne pas augmenter `--workers` au-delà de `1` : les verrous d'écriture Plex, la déduplication des webhooks, le scheduler interne et le buffer de logs de la Web UI doivent rester dans un seul processus.

---

## Variables d'environnement

| Variable | Défaut | Description |
| :--- | :--- | :--- |
| `PLEX_URL` | *(requis)* | URL du serveur Plex (ex. `http://10.0.0.55:32400`) |
| `PLEX_TOKEN` | *(requis)* | Token d'authentification Plex (`X-Plex-Token`) |
| `RADARR_URL` | *(vide)* | URL de Radarr (désactivé si vide) |
| `RADARR_API_KEY` | *(vide)* | Clé API Radarr |
| `SONARR_URL` | *(vide)* | URL de Sonarr (désactivé si vide) |
| `SONARR_API_KEY` | *(vide)* | Clé API Sonarr |
| `ENABLE_UI` | `true` | Active (`true`) ou désactive complètement (`false`) la Web UI et les routes `/api/*` |
| `CONFIG_PATH` | `./config.json` | Chemin du fichier JSON de configuration persistante et d'état des syncs |
| `ALLOWED_TAGS` | *(vide)* | Tags gérés par défaut (séparés par des virgules), utilisés tant que `config.json` n'existe pas |
| `PLEX_LIBRARIES` | *(vide)* | Noms des bibliothèques Plex à cibler (séparés par des virgules, vide = toutes les bibliothèques Films et Séries) |
| `REMOVE_UNMATCHED` | `true` | Retire le label Plex si le tag n'est plus sur le média dans *arr (valeur initiale) |
| `SYNC_INTERVAL_HOURS` | `0` | Fréquence de synchronisation complète automatique en heures (`0` = désactivée, max `720`) |
| `SYNC_ON_STARTUP` | `false` | Lance une synchronisation complète au démarrage du conteneur (`true`/`false`) |
| `RETRIES` | `10` | Nombre de tentatives après un webhook si Plex n'a pas encore indexé le média |
| `RETRY_DELAY` | `30` | Délai en secondes entre deux tentatives |
| `TZ` | `UTC` | Fuseau horaire pour l'horodatage des logs (ex. `Europe/Paris`) |
| `PORT` | `5000` | Port d'écoute (hors Gunicorn) |

---

## Configuration des webhooks

### Radarr
1. Aller dans **Settings → Connect → + → Webhook**.
2. **Notification Triggers** : cocher **On File Import** et **On File Upgrade** (évènement `Download`).
3. **URL** : `http://<ip-du-serveur>:5026/radarr`
4. **Method** : `POST`
5. Cliquer sur **Test** puis **Save**.

### Sonarr
1. Aller dans **Settings → Connect → + → Webhook**.
2. **Notification Triggers** : cocher **On File Import** et **On File Upgrade** (évènement `Download`).
3. **URL** : `http://<ip-du-serveur>:5026/sonarr`
4. **Method** : `POST`
5. Cliquer sur **Test** puis **Save**.

> Les modifications manuelles de tags directement dans Radarr/Sonarr n'émettent pas de webhook `Download` : elles sont rattrapées soit par la **sync auto** (`SYNC_INTERVAL_HOURS`), soit manuellement via la Web UI ou `POST /sync` (`POST /sync/radarr`, `POST /sync/sonarr`).

---

## Comportement des tags, bibliothèques et badges UI

### Tags
- **Des tags sont sélectionnés** : seuls ces tags sont ajoutés à Plex. Si l'option de suppression est activée, un label appartenant à cette liste sera retiré de Plex dès que le tag est enlevé dans *arr.
- **Aucun tag sélectionné** : tous les tags Radarr/Sonarr sont ajoutés à Plex, sans aucune suppression automatique.

Badges des tags :
- **`R:n`** : présent dans Radarr sur `n` film(s).
- **`S:n`** : présent dans Sonarr sur `n` série(s).
- **`P`** : label déjà existant dans les bibliothèques Plex ciblées.
- **`orphelin`** : tag présent dans `config.json` (ou `ALLOWED_TAGS` initial) mais absent de Radarr et Sonarr. Le laisser coché permet de nettoyer le label résiduel dans Plex ; le décocher puis enregistrer le retire de la configuration.

### Bibliothèques Plex
- **Des bibliothèques sont cochées** : seuls ces bibliothèques sont lues et modifiées (aussi bien en sync complète que sur webhook).
- **Aucune bibliothèque cochée** : toutes les bibliothèques Plex de type `movie` (Radarr) et `show` (Sonarr) sont traitées.

Badges des bibliothèques :
- **`Films`** / **`Séries`** : type de la bibliothèque détectée sur Plex.
- **`introuvable`** : bibliothèque enregistrée dans `config.json` mais absente de Plex (renommée ou supprimée).

---

## Endpoints HTTP

| Méthode | Route | Description |
| :--- | :--- | :--- |
| `POST` | `/radarr` | Réception des webhooks Radarr (`Test`, `Download`) |
| `POST` | `/sonarr` | Réception des webhooks Sonarr (`Test`, `Download`) |
| `POST` | `/sync` | Déclenche une synchronisation complète de toutes les apps configurées |
| `POST` | `/sync/<radarr\|sonarr>` | Déclenche une synchronisation complète ciblée (Radarr ou Sonarr uniquement) |
| `GET` | `/health` | Healthcheck (`{"status": "healthy"}`) |
| `GET` | `/` | Web UI *(uniquement si `ENABLE_UI=true`)* |
| `GET` | `/api/overview` | Statuts des services, tags, bibliothèques Plex et configuration *(si `ENABLE_UI=true`)* |
| `GET` | `/api/state` | Tâches en cours, dates des dernières syncs et logs *(si `ENABLE_UI=true`)* |
| `POST` | `/api/config` | Sauvegarde la configuration dans `config.json` en préservant `last_sync_ts` *(si `ENABLE_UI=true`)* |
| `POST` | `/api/sync` | Lance une sync complète (`{"dry_run": true\|false, "targets": ["radarr", "sonarr"]}`) *(si `ENABLE_UI=true`)* |

---

## Sécurité

- La Web UI n'intègre pas d'authentification : gardez le port exposé uniquement sur votre réseau local, ou placez-le derrière un reverse proxy avec authentification (Authelia, Authentik, Basic Auth, etc.).
