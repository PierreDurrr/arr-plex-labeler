"""Recopie les tags Radarr/Sonarr en labels Plex, avec Web UI optionnelle."""
from collections import deque
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import threading
import time

import requests
from flask import Flask, Response, jsonify, request
from plexapi.exceptions import NotFound
from plexapi.server import PlexServer

app = Flask(__name__)

# --- Logs en mémoire pour la Web UI ---
LOG_BUFFER = deque(maxlen=200)
log_lock = threading.Lock()


class MemoryLogHandler(logging.Handler):
    def emit(self, record):
        entry = {
            "ts": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
            "level": record.levelname,
            "msg": self.format(record),
        }
        with log_lock:
            LOG_BUFFER.append(entry)


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("arr2plex")
mem_handler = MemoryLogHandler()
mem_handler.setFormatter(logging.Formatter("%(message)s"))
log.addHandler(mem_handler)

# --- Variables d'environnement ---
PLEX_URL = os.environ["PLEX_URL"].rstrip("/")
PLEX_TOKEN = os.environ["PLEX_TOKEN"]
ENABLE_UI = os.environ.get("ENABLE_UI", "true").lower() in ("1", "true", "yes", "on")
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "./config.json"))
RETRIES = int(os.environ.get("RETRIES", "10"))
RETRY_DELAY = int(os.environ.get("RETRY_DELAY", "30"))
SCHEDULER_RETRY_COOLDOWN = 900  # 15 min avant de retenter une sync auto en échec


def arr_config(prefix, endpoint, plex_type, source, id_field):
    return {
        "url": os.environ.get(f"{prefix}_URL", "").rstrip("/"),
        "key": os.environ.get(f"{prefix}_API_KEY", ""),
        "endpoint": endpoint,
        "plex_type": plex_type,
        "source": source,
        "id_field": id_field,
    }


APPS = {
    "radarr": arr_config("RADARR", "movie", "movie", "tmdb", "tmdbId"),
    "sonarr": arr_config("SONARR", "series", "show", "tvdb", "tvdbId"),
}

http = requests.Session()
config_lock = threading.Lock()
plex_lock = threading.Lock()
inflight_lock = threading.Lock()
inflight = set()
last_sched_attempt = {}


# --- Configuration persistante ---
def parse_bool_env(name, default="false"):
    return os.environ.get(name, default).lower() in ("1", "true", "yes", "on")


def default_config():
    env_tags = sorted({t.strip().lower() for t in os.environ.get("ALLOWED_TAGS", "").split(",") if t.strip()})
    env_libs = sorted({l.strip() for l in os.environ.get("PLEX_LIBRARIES", "").split(",") if l.strip()})
    return {
        "allowed_tags": env_tags,
        "plex_libraries": env_libs,
        "remove_unmatched": parse_bool_env("REMOVE_UNMATCHED", "true"),
        "sync_interval_hours": max(0, int(os.environ.get("SYNC_INTERVAL_HOURS", "0"))),
        "sync_on_startup": parse_bool_env("SYNC_ON_STARTUP", "false"),
        "last_sync_ts": {},
    }


def normalize_config(data):
    base = default_config()
    tags = data.get("allowed_tags", base["allowed_tags"])
    libs = data.get("plex_libraries", base["plex_libraries"])
    raw_ts = data.get("last_sync_ts", {})
    clean_ts = {}
    if isinstance(raw_ts, dict):
        for k, v in raw_ts.items():
            if k in APPS:
                try:
                    clean_ts[k] = float(v)
                except (TypeError, ValueError):
                    pass
    return {
        "allowed_tags": sorted({str(t).strip().lower() for t in tags if str(t).strip()}),
        "plex_libraries": sorted({str(l).strip() for l in libs if str(l).strip()}),
        "remove_unmatched": bool(data.get("remove_unmatched", base["remove_unmatched"])),
        "sync_interval_hours": max(0, min(720, int(data.get("sync_interval_hours", base["sync_interval_hours"])))),
        "sync_on_startup": bool(data.get("sync_on_startup", base["sync_on_startup"])),
        "last_sync_ts": clean_ts,
    }


def _read_config_unlocked():
    if CONFIG_PATH.exists():
        try:
            return normalize_config(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            log.exception("Impossible de lire %s, retour aux valeurs par défaut", CONFIG_PATH)
    return default_config()


def _write_config_unlocked(cfg):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def load_config():
    with config_lock:
        return _read_config_unlocked()


def save_config(new_data, log_change=True):
    """Met à jour les réglages tout en préservant last_sync_ts."""
    with config_lock:
        current = _read_config_unlocked()
        merged = {**current, **new_data}
        if "last_sync_ts" not in new_data:
            merged["last_sync_ts"] = current["last_sync_ts"]
        cfg = normalize_config(merged)
        _write_config_unlocked(cfg)
    if log_change:
        log.info(
            "Config enregistrée : %d tag(s), %s bibliothèque(s), suppression=%s, sync auto=%dh, démarrage=%s",
            len(cfg["allowed_tags"]),
            len(cfg["plex_libraries"]) or "toutes",
            cfg["remove_unmatched"],
            cfg["sync_interval_hours"],
            cfg["sync_on_startup"],
        )
    return cfg


def record_last_sync(name):
    with config_lock:
        cfg = _read_config_unlocked()
        cfg["last_sync_ts"][name] = time.time()
        _write_config_unlocked(cfg)


# --- Clients *arr et Plex ---
def arr_get(cfg, path):
    resp = http.get(f"{cfg['url']}/api/v3/{path}", headers={"X-Api-Key": cfg["key"]}, timeout=30)
    resp.raise_for_status()
    return resp.json()


def arr_tags_with_counts(cfg):
    try:
        items = arr_get(cfg, "tag/detail")
    except Exception:
        items = arr_get(cfg, "tag")
    result = {}
    for t in items:
        name = t["label"].strip().lower()
        ids = t.get("movieIds") if "movieIds" in t else t.get("seriesIds", [])
        result[name] = len(ids)
    return result


def plex_sections(plex_type=None, allowed_libraries=None):
    plex = PlexServer(PLEX_URL, PLEX_TOKEN, timeout=30)
    sections = plex.library.sections()
    if plex_type is not None:
        sections = [s for s in sections if s.type == plex_type]
    if allowed_libraries:
        wanted_libs = {l.lower() for l in allowed_libraries}
        sections = [s for s in sections if s.title.lower() in wanted_libs]
    return sections


def current_labels(section, tags):
    choices = {c.title.lower(): c for c in section.listFilterChoices("label")}
    return {
        tag: (choices[tag].title, {i.ratingKey for i in section.search(label=choices[tag])})
        for tag in tags
        if tag in choices
    }


def apply_labels(item, to_add, to_remove, already_reloaded=False, dry_run=False):
    if dry_run:
        log.info("[SIMULATION] %s : +%s -%s", item.title, to_add, to_remove)
        return
    if not already_reloaded:
        item.reload()
    if to_add:
        item.addLabel(to_add)
    if to_remove:
        item.removeLabel(to_remove)
    log.info("%s : +%s -%s", item.title, to_add, to_remove)


def sync_single(cfg, guid, wanted, allowed, allowed_libs, remove_unmatched, dry_run=False):
    found = False
    for section in plex_sections(cfg["plex_type"], allowed_libs):
        try:
            item = section.getGuid(guid)
        except NotFound:
            continue
        found = True
        item.reload()
        existing = {lbl.tag.lower(): lbl.tag for lbl in item.labels}
        to_add = sorted(t for t in wanted if t not in existing)
        to_remove = [
            orig for low, orig in existing.items()
            if remove_unmatched and low in allowed and low not in wanted
        ]
        if to_add or to_remove:
            apply_labels(item, to_add, to_remove, already_reloaded=True, dry_run=dry_run)
    return found


def sync_bulk(cfg, wanted_by_guid, managed, allowed, allowed_libs, remove_unmatched, dry_run=False):
    found, changed = set(), 0
    sections = plex_sections(cfg["plex_type"], allowed_libs)
    if not sections:
        log.warning("Aucune bibliothèque Plex de type '%s' ne correspond au filtre %s", cfg["plex_type"], allowed_libs or "toutes")
        return found, changed
    for section in sections:
        targets = []
        for item in section.all():
            for guid in item.guids:
                if guid.id in wanted_by_guid:
                    targets.append((item, wanted_by_guid[guid.id]))
                    found.add(guid.id)
                    break
        if not targets:
            continue
        labels = current_labels(section, managed)
        for item, wanted in targets:
            key = item.ratingKey
            to_add = sorted(t for t in wanted if t not in labels or key not in labels[t][1])
            to_remove = [
                label for tag, (label, keys) in labels.items()
                if remove_unmatched and tag in allowed and tag not in wanted and key in keys
            ]
            if to_add or to_remove:
                apply_labels(item, to_add, to_remove, dry_run=dry_run)
                changed += 1
    return found, changed


def sync(name, item_id=None, dry_run=False):
    cfg = APPS[name]
    state = load_config()
    allowed = set(state["allowed_tags"])
    allowed_libs = state["plex_libraries"]
    remove_unmatched = state["remove_unmatched"]

    tag_names = {t["id"]: t["label"].strip().lower() for t in arr_get(cfg, "tag")}
    path = cfg["endpoint"] if item_id is None else f"{cfg['endpoint']}/{item_id}"
    data = arr_get(cfg, path)
    entries = data if item_id is None else [data]

    wanted_by_guid, titles = {}, {}
    for entry in entries:
        ext_id = entry.get(cfg["id_field"])
        if not ext_id:
            continue
        guid = f"{cfg['source']}://{ext_id}"
        wanted = {tag_names[i] for i in entry.get("tags", []) if i in tag_names}
        wanted_by_guid[guid] = wanted & allowed if allowed else wanted
        titles[guid] = entry["title"]

    prefix = "[SIMULATION] " if dry_run else ""
    with plex_lock:
        started = time.monotonic()
        if item_id is not None:
            found = {
                g for g, w in wanted_by_guid.items()
                if sync_single(cfg, g, w, allowed, allowed_libs, remove_unmatched, dry_run=dry_run)
            }
            log.info("%s%s (%s) : terminé en %.2f s", prefix, name, item_id, time.monotonic() - started)
        else:
            managed = allowed or set(tag_names.values())
            found, changed = sync_bulk(cfg, wanted_by_guid, managed, allowed, allowed_libs, remove_unmatched, dry_run=dry_run)
            log.info("%s%s : terminé en %.1f s, %d modification(s)", prefix, name, time.monotonic() - started, changed)

    if item_id is None and not dry_run:
        record_last_sync(name)

    return [title for guid, title in titles.items() if guid not in found]


def run(name, item_id=None, dry_run=False):
    key = (name, item_id)
    try:
        attempts = 1 if item_id is None else RETRIES
        for attempt in range(1, attempts + 1):
            try:
                missing = sync(name, item_id, dry_run=dry_run)
                if not missing:
                    log.info("%s : synchronisation terminée", name)
                    return
                log.warning("%s : %d élément(s) absent(s) de Plex, ex. %s", name, len(missing), missing[:3])
            except Exception:
                log.exception("Erreur de synchronisation %s", name)
            if attempt < attempts:
                time.sleep(RETRY_DELAY)
    finally:
        with inflight_lock:
            inflight.discard(key)


def start(name, item_id=None, dry_run=False):
    if name not in APPS or not APPS[name]["url"]:
        return False
    key = (name, item_id)
    with inflight_lock:
        if key in inflight:
            log.info("%s (%s) : déjà en cours, ignoré", name, item_id)
            return False
        inflight.add(key)
    threading.Thread(target=run, args=(name, item_id, dry_run), daemon=True).start()
    return True


# --- Sync au démarrage & périodique persistante ---
def scheduler_loop():
    time.sleep(5)
    startup_cfg = load_config()
    if startup_cfg["sync_on_startup"]:
        log.info("Synchronisation au démarrage activée")
        for name in APPS:
            if APPS[name]["url"]:
                last_sched_attempt[name] = time.time()
                start(name)

    while True:
        time.sleep(30)
        cfg = load_config()
        interval = cfg["sync_interval_hours"]
        if interval <= 0:
            continue
        now = time.time()
        for name in APPS:
            if not APPS[name]["url"]:
                continue
            last_done = cfg["last_sync_ts"].get(name, 0)
            last_try = last_sched_attempt.get(name, 0)
            if (now - last_done) >= interval * 3600 and (now - last_try) >= SCHEDULER_RETRY_COOLDOWN:
                last_sched_attempt[name] = now
                log.info("Déclenchement de la synchronisation périodique pour %s (%dh)", name, interval)
                start(name)


threading.Thread(target=scheduler_loop, daemon=True).start()


# --- Webhooks & Health ---
def webhook(name, field):
    data = request.get_json(force=True, silent=True) or {}
    event = data.get("eventType")
    log.info("%s : évènement %s", name, event)
    if event == "Test":
        return jsonify(status="ok")
    if event != "Download":
        return jsonify(status="skipped", event=event)
    item_id = (data.get(field) or {}).get("id")
    if not item_id:
        return jsonify(status="error", detail="identifiant manquant"), 400
    started = start(name, item_id)
    return jsonify(status="accepted" if started else "deduplicated"), 202


@app.post("/radarr")
def radarr_webhook():
    return webhook("radarr", "movie")


@app.post("/sonarr")
def sonarr_webhook():
    return webhook("sonarr", "series")


@app.post("/sync")
def sync_all():
    for name in APPS:
        start(name)
    return jsonify(status="accepted"), 202


@app.post("/sync/<name>")
def sync_target(name):
    if name not in APPS:
        return jsonify(status="error", detail="application inconnue"), 404
    if not APPS[name]["url"]:
        return jsonify(status="error", detail=f"{name} non configuré"), 400
    started = start(name)
    return jsonify(status="accepted" if started else "deduplicated", target=name), 202


@app.get("/health")
def health():
    return jsonify(status="healthy")


# --- Web UI optionnelle ---
UI_HTML = """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Arr → Plex Labels</title>
<style>
  :root {
    --bg: #111318; --card: #1a1e26; --border: #2a303c;
    --text: #e6e9ef; --muted: #8b94a5; --accent: #e5a00d;
    --ok: #22c55e; --err: #ef4444; --warn: #f59e0b; --radarr: #f59e0b; --sonarr: #38bdf8; --plex: #a855f7;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.5 system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }
  .wrap { max-width: 980px; margin: 0 auto; padding: 20px 16px 40px; display: grid; gap: 16px; }
  header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
  h1 { margin: 0; font-size: 1.25rem; display: flex; align-items: center; gap: 10px; }
  h2 { margin: 0 0 12px; font-size: 1rem; }
  .head-row { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; gap: 8px; }
  .head-row h2 { margin: 0; }
  .pills { display: flex; flex-wrap: wrap; gap: 8px; }
  .pill { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px;
          background: var(--card); border: 1px solid var(--border); font-size: 12px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
  .dot.ok { background: var(--ok); } .dot.err { background: var(--err); }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; align-items: center; }
  input[type=search], input[type=number] {
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 7px 10px; font: inherit;
  }
  input[type=search] { flex: 1; min-width: 180px; }
  input[type=number] { width: 80px; }
  button {
    background: #252b37; color: var(--text); border: 1px solid var(--border); border-radius: 6px;
    padding: 7px 12px; font: inherit; cursor: pointer; transition: .15s;
  }
  button:hover:not(:disabled) { border-color: var(--accent); }
  button.primary { background: var(--accent); color: #111; border-color: var(--accent); font-weight: 600; }
  button.primary:hover:not(:disabled) { filter: brightness(1.08); }
  button.btn-radarr { border-color: #5c4212; color: var(--radarr); }
  button.btn-sonarr { border-color: #164863; color: var(--sonarr); }
  button:disabled { opacity: .45; cursor: not-allowed; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 8px; max-height: 300px; overflow-y: auto; }
  .item-box {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 8px 10px; border: 1px solid var(--border); border-radius: 7px; background: var(--bg); cursor: pointer;
  }
  .item-box:has(input:checked) { border-color: var(--accent); background: #1e1c15; }
  .item-left { display: flex; align-items: center; gap: 8px; overflow: hidden; }
  .item-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .badges { display: flex; gap: 4px; flex-shrink: 0; }
  .badge { font-size: 11px; padding: 1px 6px; border-radius: 4px; font-weight: 600; }
  .b-r { background: #3b2a09; color: var(--radarr); }
  .b-s { background: #0c2b3d; color: var(--sonarr); }
  .b-p { background: #2c163d; color: var(--plex); }
  .b-o { background: #2a2d36; color: var(--muted); }
  .hint { color: var(--muted); font-size: 12px; margin-top: 8px; }
  .opts { display: flex; flex-wrap: wrap; gap: 14px 22px; align-items: center; margin-bottom: 14px; }
  .opts label { display: inline-flex; align-items: center; gap: 8px; cursor: pointer; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .sep { width: 1px; height: 24px; background: var(--border); margin: 0 4px; }
  .dry-toggle { display: inline-flex; align-items: center; gap: 6px; padding: 6px 10px; border-radius: 6px;
                border: 1px dashed var(--border); font-size: 13px; cursor: pointer; color: var(--muted); }
  .dry-toggle:has(input:checked) { border-color: var(--warn); color: var(--warn); background: #261f10; }
  .toast { margin-left: auto; font-size: 13px; color: var(--ok); }
  .logs {
    background: #0b0d11; border: 1px solid var(--border); border-radius: 7px; padding: 10px;
    font: 12px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; height: 240px; overflow-y: auto;
  }
  .log-line { white-space: pre-wrap; word-break: break-word; }
  .lvl-WARNING { color: var(--warn); } .lvl-ERROR { color: var(--err); } .ts { color: var(--muted); margin-right: 8px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Arr → Plex Labels</h1>
    <div class="pills" id="status-pills">
      <span class="pill"><span class="dot"></span>Chargement...</span>
    </div>
  </header>

  <section class="card">
    <div class="head-row">
      <h2>Tags à synchroniser</h2>
      <button onclick="loadOverview()">Rafraîchir</button>
    </div>
    <div class="toolbar">
      <input type="search" id="search" placeholder="Filtrer les tags..." oninput="renderTags()">
      <button onclick="selectTags('all')">Tout</button>
      <button onclick="selectTags('used')">Utilisés</button>
      <button onclick="selectTags('none')">Aucun</button>
    </div>
    <div class="grid" id="tag-grid"></div>
    <div class="hint" id="tag-hint"></div>
  </section>

  <section class="card">
    <div class="head-row">
      <h2>Bibliothèques Plex ciblées</h2>
      <div style="display:flex;gap:6px">
        <button onclick="selectLibs('all')">Toutes</button>
        <button onclick="selectLibs('none')">Effacer filtre</button>
      </div>
    </div>
    <div class="grid" id="lib-grid"></div>
    <div class="hint" id="lib-hint"></div>
  </section>

  <section class="card">
    <h2>Options & Synchronisation</h2>
    <div class="opts">
      <label><input type="checkbox" id="remove-unmatched"> Retirer le label Plex si le tag est enlevé dans *arr</label>
      <label><input type="checkbox" id="sync-on-startup"> Synchroniser au démarrage du conteneur</label>
      <label>Sync auto toutes les <input type="number" id="interval" min="0" max="720" value="0"> h <span class="hint" style="margin:0">(0 = off)</span></label>
    </div>
    <div class="actions">
      <button class="primary" onclick="saveConfig()">Enregistrer</button>
      <span class="sep"></span>
      <label class="dry-toggle"><input type="checkbox" id="dry-run"> Simulation (Dry-Run)</label>
      <button id="btn-sync-all" onclick="triggerSync(['radarr', 'sonarr'])">Sync Tout</button>
      <button id="btn-sync-radarr" class="btn-radarr" onclick="triggerSync(['radarr'])">Sync Radarr</button>
      <button id="btn-sync-sonarr" class="btn-sonarr" onclick="triggerSync(['sonarr'])">Sync Sonarr</button>
      <span class="toast" id="toast"></span>
    </div>
    <div class="hint" id="sync-meta"></div>
  </section>

  <section class="card">
    <div class="head-row">
      <h2>Activité récente <span id="running-badge" class="hint"></span></h2>
      <button onclick="copyLogs()">Copier</button>
    </div>
    <div class="logs" id="logs"></div>
  </section>
</div>

<script>
let allTags = [];
let allLibs = [];
let selectedTags = new Set();
let selectedLibs = new Set();

const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function flash(msg, isErr=false) {
  const el = document.getElementById('toast');
  el.style.color = isErr ? 'var(--err)' : 'var(--ok)';
  el.textContent = msg;
  setTimeout(() => { if (el.textContent === msg) el.textContent = ''; }, 3500);
}

async function loadOverview() {
  const res = await fetch('/api/overview');
  const data = await res.json();
  allTags = data.tags;
  allLibs = data.libraries;
  selectedTags = new Set(data.config.allowed_tags);
  selectedLibs = new Set(data.config.plex_libraries);
  document.getElementById('remove-unmatched').checked = data.config.remove_unmatched;
  document.getElementById('sync-on-startup').checked = data.config.sync_on_startup;
  document.getElementById('interval').value = data.config.sync_interval_hours;

  const pills = ['plex', 'radarr', 'sonarr'].map(k => {
    const s = data.status[k];
    if (s.configured === false) return `<span class="pill" title="Non configuré"><span class="dot"></span>${k} (off)</span>`;
    return `<span class="pill" title="${esc(s.detail)}"><span class="dot ${s.ok ? 'ok' : 'err'}"></span>${k}</span>`;
  }).join('');
  document.getElementById('status-pills').innerHTML = pills;

  const radarrOn = data.status.radarr.configured !== false;
  const sonarrOn = data.status.sonarr.configured !== false;
  document.getElementById('btn-sync-radarr').disabled = !radarrOn;
  document.getElementById('btn-sync-sonarr').disabled = !sonarrOn;
  document.getElementById('btn-sync-all').disabled = !radarrOn && !sonarrOn;

  renderTags();
  renderLibs();
}

function renderTags() {
  const q = document.getElementById('search').value.trim().toLowerCase();
  const filtered = allTags.filter(t => t.name.includes(q));
  const grid = document.getElementById('tag-grid');
  grid.innerHTML = filtered.length ? filtered.map(t => {
    const badges = [];
    if (t.radarr !== null) badges.push(`<span class="badge b-r" title="Radarr">R:${t.radarr}</span>`);
    if (t.sonarr !== null) badges.push(`<span class="badge b-s" title="Sonarr">S:${t.sonarr}</span>`);
    if (t.in_plex) badges.push(`<span class="badge b-p" title="Label déjà présent dans Plex">P</span>`);
    if (t.radarr === null && t.sonarr === null) badges.push(`<span class="badge b-o" title="Absent de *arr">orphelin</span>`);
    return `<label class="item-box">
      <span class="item-left">
        <input type="checkbox" data-tag="${esc(t.name)}" ${selectedTags.has(t.name) ? 'checked' : ''} onchange="toggleTag(this)">
        <span class="item-name" title="${esc(t.name)}">${esc(t.name)}</span>
      </span>
      <span class="badges">${badges.join('')}</span>
    </label>`;
  }).join('') : '<div class="hint">Aucun tag trouvé.</div>';

  document.getElementById('tag-hint').textContent = selectedTags.size
    ? `${selectedTags.size} tag(s) sélectionné(s). Seuls ces tags seront gérés dans Plex.`
    : `Aucun tag coché : mode « tous les tags » en ajout uniquement (aucune suppression de label Plex).`;
}

function renderLibs() {
  const grid = document.getElementById('lib-grid');
  const selectedLower = new Set([...selectedLibs].map(l => l.toLowerCase()));
  grid.innerHTML = allLibs.length ? allLibs.map(l => {
    const badge = l.type === 'movie'
      ? '<span class="badge b-r">Films</span>'
      : l.type === 'show'
        ? '<span class="badge b-s">Séries</span>'
        : '<span class="badge b-o">introuvable</span>';
    const checked = selectedLower.has(l.title.toLowerCase());
    return `<label class="item-box">
      <span class="item-left">
        <input type="checkbox" data-lib="${esc(l.title)}" ${checked ? 'checked' : ''} onchange="toggleLib(this)">
        <span class="item-name" title="${esc(l.title)}">${esc(l.title)}</span>
      </span>
      <span class="badges">${badge}</span>
    </label>`;
  }).join('') : '<div class="hint">Aucune bibliothèque Plex détectée.</div>';

  document.getElementById('lib-hint').textContent = selectedLibs.size
    ? `${selectedLibs.size} bibliothèque(s) ciblée(s). Les autres bibliothèques Plex seront ignorées.`
    : `Aucune bibliothèque cochée : toutes les bibliothèques Films et Séries de Plex seront synchronisées.`;
}

function toggleTag(el) {
  el.checked ? selectedTags.add(el.dataset.tag) : selectedTags.delete(el.dataset.tag);
  renderTags();
}

function toggleLib(el) {
  const target = el.dataset.lib;
  for (const existing of [...selectedLibs]) {
    if (existing.toLowerCase() === target.toLowerCase()) selectedLibs.delete(existing);
  }
  if (el.checked) selectedLibs.add(target);
  renderLibs();
}

function selectTags(mode) {
  if (mode === 'none') selectedTags.clear();
  if (mode === 'all') allTags.forEach(t => selectedTags.add(t.name));
  if (mode === 'used') {
    selectedTags.clear();
    allTags.forEach(t => { if ((t.radarr || 0) + (t.sonarr || 0) > 0) selectedTags.add(t.name); });
  }
  renderTags();
}

function selectLibs(mode) {
  selectedLibs.clear();
  if (mode === 'all') allLibs.filter(l => l.type).forEach(l => selectedLibs.add(l.title));
  renderLibs();
}

async function saveConfig() {
  const payload = {
    allowed_tags: [...selectedTags],
    plex_libraries: [...selectedLibs],
    remove_unmatched: document.getElementById('remove-unmatched').checked,
    sync_on_startup: document.getElementById('sync-on-startup').checked,
    sync_interval_hours: parseInt(document.getElementById('interval').value || '0', 10),
  };
  const res = await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
  });
  res.ok ? flash('Configuration enregistrée') : flash('Erreur de sauvegarde', true);
  return res.ok;
}

async function triggerSync(targets) {
  const dryRun = document.getElementById('dry-run').checked;
  if (!(await saveConfig())) return;
  const res = await fetch('/api/sync', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({dry_run: dryRun, targets})
  });
  const data = await res.json();
  if (!res.ok) return flash(data.detail || 'Erreur', true);
  const label = data.started.length ? data.started.join(' + ') : 'aucune (déjà en cours)';
  flash((dryRun ? 'Simulation : ' : 'Sync lancée : ') + label);
  pollState();
}

async function pollState() {
  try {
    const res = await fetch('/api/state');
    const data = await res.json();
    const running = data.inflight.length;
    document.getElementById('running-badge').textContent = running ? `(${running} tâche(s) en cours...)` : '';
    const meta = Object.entries(data.last_sync).map(([k, v]) => `${k}: ${v}`).join(' · ');
    document.getElementById('sync-meta').textContent = meta ? `Dernière sync complète — ${meta}` : 'Aucune sync complète enregistrée.';

    const box = document.getElementById('logs');
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
    box.innerHTML = data.logs.map(l =>
      `<div class="log-line lvl-${esc(l.level)}"><span class="ts">${esc(l.ts)}</span>${esc(l.msg)}</div>`
    ).join('');
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch {}
}

function copyLogs() {
  navigator.clipboard.writeText(document.getElementById('logs').innerText);
  flash('Logs copiés');
}

loadOverview();
pollState();
setInterval(pollState, 3000);
</script>
</body>
</html>"""


if ENABLE_UI:
    @app.get("/")
    def ui_index():
        return Response(UI_HTML, mimetype="text/html; charset=utf-8")

    @app.get("/api/overview")
    def api_overview():
        cfg = load_config()
        status = {}
        tags_map = {}
        libs_map = {}

        # Plex
        plex_labels = set()
        try:
            all_sections = [s for s in plex_sections() if s.type in ("movie", "show")]
            selected_lower = {l.lower() for l in cfg["plex_libraries"]}
            for s in all_sections:
                libs_map[s.title.lower()] = {"title": s.title, "type": s.type}
                if not selected_lower or s.title.lower() in selected_lower:
                    plex_labels.update(c.title.lower() for c in s.listFilterChoices("label"))
            status["plex"] = {"ok": True, "detail": f"{len(all_sections)} bibliothèque(s), {len(plex_labels)} label(s)"}
        except Exception as e:
            status["plex"] = {"ok": False, "detail": str(e)}

        # Conserver les bibliothèques en config même si introuvables dans Plex
        for lib in cfg["plex_libraries"]:
            libs_map.setdefault(lib.lower(), {"title": lib, "type": None})

        # Radarr & Sonarr
        for name, app_cfg in APPS.items():
            if not app_cfg["url"]:
                status[name] = {"ok": False, "configured": False, "detail": "URL non définie"}
                continue
            try:
                counts = arr_tags_with_counts(app_cfg)
                status[name] = {"ok": True, "configured": True, "detail": f"{len(counts)} tag(s)"}
                for tag_name, count in counts.items():
                    entry = tags_map.setdefault(tag_name, {"name": tag_name, "radarr": None, "sonarr": None, "in_plex": tag_name in plex_labels})
                    entry[name] = count
            except Exception as e:
                status[name] = {"ok": False, "configured": True, "detail": str(e)}

        # Conserver les tags cochés en config même s'ils n'existent plus dans *arr
        for tag_name in cfg["allowed_tags"]:
            tags_map.setdefault(tag_name, {"name": tag_name, "radarr": None, "sonarr": None, "in_plex": tag_name in plex_labels})

        tags_list = sorted(tags_map.values(), key=lambda x: x["name"])
        libs_list = sorted(libs_map.values(), key=lambda x: (x["type"] or "z", x["title"].lower()))
        return jsonify(status=status, tags=tags_list, libraries=libs_list, config=cfg)

    @app.get("/api/state")
    def api_state():
        cfg = load_config()
        formatted_sync = {
            k: datetime.fromtimestamp(ts).strftime("%d/%m %H:%M")
            for k, ts in sorted(cfg["last_sync_ts"].items())
        }
        with inflight_lock:
            running = list(inflight)
        with log_lock:
            logs = list(LOG_BUFFER)
        return jsonify(inflight=running, last_sync=formatted_sync, logs=logs)

    @app.post("/api/config")
    def api_save_config():
        data = request.get_json(force=True, silent=True) or {}
        allowed_keys = {"allowed_tags", "plex_libraries", "remove_unmatched", "sync_interval_hours", "sync_on_startup"}
        clean = {k: v for k, v in data.items() if k in allowed_keys}
        return jsonify(save_config(clean))

    @app.post("/api/sync")
    def api_trigger_sync():
        data = request.get_json(force=True, silent=True) or {}
        dry_run = bool(data.get("dry_run", False))
        targets = data.get("targets") or list(APPS.keys())
        started = [name for name in targets if name in APPS and start(name, dry_run=dry_run)]
        return jsonify(status="accepted", dry_run=dry_run, started=started), 202


if __name__ == "__main__":
    cfg = load_config()
    log.info(
        "Web UI : %s | Tags : %s | Bibliothèques : %s",
        "activée" if ENABLE_UI else "désactivée",
        cfg["allowed_tags"] or "tous (ajout seul)",
        cfg["plex_libraries"] or "toutes",
    )
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
