import json
import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import secrets
import threading
import time
import traceback

import pandas as pd
import requests
from flask import (
    Flask,
    Response,
    jsonify,
    render_template,
    request,
    stream_with_context,
)

from demarche import (
    DOSSIER_STATE_LABELS,
    download_file,
    get_demarche_meta,
    iter_dossiers,
    scan_fields,
)
from grist import (
    add_rows,
    build_columns,
    BATCH_SIZE,
    NUMERIC_TYPES,
    column_types,
    convert_columns_to_text,
    create_table,
    data_columns,
    delete_rows,
    df_to_records,
    ensure_columns,
    existing_dossiers,
    find_table,
    get_doc,
    infer_grist_type,
    list_columns,
    list_tables,
    to_cell,
)
from profils import Profil, apply_profile, load_profiles, suggest_profile
from tableur import ColumnRegistry, read_table
from utils import unique_table_names

app = Flask(__name__)

# Jobs d'import en attente : les tokens restent côté serveur, l'EventSource ne reçoit qu'un ID
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
JOB_TTL = 300  # secondes
DUPLICATE_MODES = ("skip", "update", "append")
PREFETCH = 16           # dossiers dont les PJ sont téléchargées en avance
# Téléchargements simultanés. 2 par défaut : au-delà, des réseaux d'administration coupent les connexions
# TLS simultanées vers le serveur de fichiers DN (constaté : 2 OK, 4 tous en SSLError). 1 = un par un.
DOWNLOAD_WORKERS = max(1, int(os.getenv("DOWNLOAD_WORKERS", "2")))
FLUSH_SECONDS = 3       # écriture Grist groupée au plus tard toutes les N secondes


def sse(data: dict) -> str:
    return f"data: {json.dumps(data, default=str)}\n\n"


def read_file(content: bytes, kind: str, registry: ColumnRegistry, options: dict) -> pd.DataFrame:
    """Lit un tableur et retourne un DataFrame aux colonnes identifiées par le registre de la table."""
    df = read_table(content, kind, known_headers=registry.known_headers(), **options)
    return registry.apply(df)


def file_to_df(f: dict, ds_token: str, dossier_number: int, registry: ColumnRegistry,
               options: dict, content: bytes | None = None) -> pd.DataFrame:
    """Lit un tableur DN et ajoute le n° de dossier et le nom du fichier source."""
    filename = (f.get("filename") or "").strip()
    if content is None:
        content = download_file(f["url"], ds_token)
    df = read_file(content, f["kind"], registry, options)
    df.insert(0, registry.id_for("source_filename"), filename)
    df.insert(0, registry.id_for("dossier_number"), dossier_number)
    return df


def profile_to_df(f: dict, dossier_number: int, profil: Profil, options: dict,
                  content: bytes) -> tuple[pd.DataFrame, dict]:
    """Lit un fichier selon un profil et ajoute le n° de dossier et le nom du fichier source."""
    df, infos = apply_profile(content, f["kind"], profil, options)
    df.insert(0, "source_filename", (f.get("filename") or "").strip())
    df.insert(0, "dossier_number", dossier_number)
    infos["types"] = {"dossier_number": "Int", "source_filename": "Text", **infos["types"]}
    return df, infos


def build_preview(content: bytes, f: dict, options: dict, profil: Profil | None = None) -> dict:
    """Aperçu d'un fichier d'exemple : colonnes, types, 5 premières lignes, nombre de lignes."""
    if profil:
        df, infos = apply_profile(content, f["kind"], profil, options)
        types, labels, warnings = infos["types"], {c.cible: c.cible for c in profil.colonnes}, infos["warnings"]
    else:
        reg = ColumnRegistry()
        df = read_file(content, f["kind"], reg, options)
        types, labels, warnings = {c: infer_grist_type(df[c]) for c in df.columns}, reg.labels, []
    schema = []
    for col in df.columns:
        non_null = df[col].dropna()
        sample = to_cell(non_null.iloc[0], types[col]) if not non_null.empty else None
        schema.append({"id": col, "original": labels.get(col, col), "type": types[col],
                       "sample": "" if sample is None else str(sample)})
    return {
        "schema": schema,
        "headers": [labels.get(c, c) for c in df.columns],
        "rows": [[to_cell(v, types[c]) for c, v in zip(df.columns, row, strict=True)]
                 for row in df.head(5).itertuples(index=False, name=None)],
        "sample_rows": len(df),
        "profil": profil.nom if profil else None,
        "warnings": warnings,
    }


def _profiles_for(body: dict) -> tuple[dict, list[str]]:
    """Profils du document Grist indiqué dans la requête ({} si pas de document ou pas de profils)."""
    if not body.get("grist_token") or not body.get("doc_id"):
        return {}, []
    try:
        return load_profiles(body["doc_id"].strip(), body["grist_token"].strip())
    except requests.RequestException as e:
        return {}, [f"Profils Grist illisibles : {e}"]


def _read_options(body: dict) -> dict:
    return {
        "compact_text": bool(body.get("compact_text")),
        "require_first_col": body.get("require_first_col", True) is not False,
    }


def _parse_states(raw) -> list[str] | None:
    states = [s for s in (raw or []) if s in DOSSIER_STATE_LABELS]
    return states or None


def _parse_groupes(raw) -> list[int] | None:
    return [int(g) for g in (raw or [])] or None


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/export")
def export_widget():
    """Vue personnalisée Grist : exporte une colonne de texte en fichier .txt (une valeur par ligne)."""
    return render_template("export.html")


@app.route("/api/meta", methods=["POST"])
def get_meta():
    body = request.json or {}
    ds_token, demarche_number = body.get("ds_token"), body.get("demarche_number")
    if not ds_token or not demarche_number:
        return jsonify({"error": "Paramètres manquants"}), 400
    try:
        meta = get_demarche_meta(int(demarche_number), ds_token)
        meta["states"] = [{"value": k, "label": v} for k, v in DOSSIER_STATE_LABELS.items()]
        return jsonify(meta)
    except (requests.RequestException, ValueError) as e:
        return jsonify({"error": str(e)}), 502


@app.route("/api/grist-check", methods=["POST"])
def grist_check():
    """Vérifie le token et l'ID du document Grist, retourne le nom du document."""
    body = request.json or {}
    if not body.get("grist_token") or not body.get("doc_id"):
        return jsonify({"error": "Token et ID du document requis"}), 400
    try:
        return jsonify(get_doc(body["doc_id"].strip(), body["grist_token"].strip()))
    except (PermissionError, LookupError) as e:
        return jsonify({"error": str(e)}), 400
    except requests.RequestException as e:
        return jsonify({"error": f"Grist injoignable : {e}"}), 502


def ndjson(data: dict) -> str:
    return json.dumps(data, default=str) + "\n"


@app.route("/api/fields", methods=["POST"])
def get_fields():
    """
    Analyse les dossiers et retourne les champs PJ tableur trouvés, avec aperçu.
    Réponse en flux NDJSON : {"type": "progress", "msg"}… puis {"type": "result", …} ou {"type": "error"}.
    """
    body = request.json or {}
    ds_token, demarche_number = body.get("ds_token"), body.get("demarche_number")
    if not ds_token or not demarche_number:
        return jsonify({"error": "ds_token et demarche_number requis"}), 400
    options = _read_options(body)

    def generate():
        try:
            profiles, profile_warnings = _profiles_for(body)
            result = None
            for kind, payload in scan_fields(
                int(demarche_number), ds_token,
                states=_parse_states(body.get("states")),
                groupe_numbers=_parse_groupes(body.get("groupe_numbers")),
            ):
                if kind == "progress":
                    yield ndjson({"type": "progress", "msg": payload})
                else:
                    result = payload
            title, fields, scanned = result
            table_names = unique_table_names(fields.keys())

            fields_info = []
            with_files = [lb for lb, info in fields.items() if info["files"]]
            for label, info in fields.items():
                preview = {"schema": [], "headers": [], "rows": [], "sample_rows": None,
                           "profil": None, "warnings": []}
                example = None
                profil = profiles.get(suggest_profile(profiles, label))
                if info["files"]:
                    f = info["files"][0]
                    example = {k: f.get(k) for k in ("url", "filename", "kind", "contentType")}
                    pos = with_files.index(label) + 1
                    yield ndjson({"type": "progress",
                                  "msg": f"Aperçu {pos}/{len(with_files)} « {label} » : lecture de "
                                         f"{(f.get('filename') or '').strip()}…"})
                    try:
                        content = download_file(f["url"], ds_token)
                        preview = build_preview(content, f, options, profil)
                    except Exception as e:  # noqa: BLE001 — fichier usager illisible : l'aperçu est juste omis
                        traceback.print_exc()
                        preview["warnings"] = [f"Aperçu impossible : {e}"]
                preview["profil"] = profil.nom if profil else None

                fields_info.append({
                    "label": label,
                    "table_name": profil.table_cible if profil else table_names[label],
                    "default_table": table_names[label],
                    "seen": info["seen"],
                    "found": bool(info["files"]),
                    "pj_seen": info["pj_seen"],
                    "exts": info["exts"],
                    "example": example,
                    **preview,
                })

            # Champs avec tableur trouvé d'abord, puis les plus fréquents
            fields_info.sort(key=lambda f: (not f["found"], -f["seen"]))
            yield ndjson({"type": "result", "title": title, "scanned": scanned, "fields": fields_info,
                          "profiles": [p.resume() for p in profiles.values()],
                          "profile_warnings": profile_warnings})
        except (requests.RequestException, ValueError) as e:
            traceback.print_exc()
            yield ndjson({"type": "error", "error": str(e)})

    return Response(stream_with_context(generate()), mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/preview", methods=["POST"])
def preview_field():
    """Recalcule l'aperçu d'un champ avec un autre profil (ou sans profil)."""
    body = request.json or {}
    example, ds_token = body.get("example") or {}, body.get("ds_token")
    if not ds_token or not example.get("url") or example.get("kind") not in ("xlsx", "xls", "ods", "csv", "txt"):
        return jsonify({"error": "Paramètres manquants"}), 400
    profil = None
    if body.get("profil"):
        profiles, _ = _profiles_for(body)
        profil = profiles.get(body["profil"])
        if not profil:
            return jsonify({"error": f"Profil « {body['profil']} » introuvable dans le document Grist"}), 404
    try:
        content = download_file(example["url"], ds_token)
        return Response(json.dumps(build_preview(content, example, _read_options(body), profil), default=str),
                        mimetype="application/json")
    except requests.RequestException as e:
        return jsonify({"error": f"Téléchargement impossible (lien expiré ?) : {e}"}), 502
    except Exception as e:  # noqa: BLE001 — fichier usager illisible
        return jsonify({"error": f"Lecture impossible : {e}"}), 422


@app.route("/api/import", methods=["POST"])
def start_import():
    """Enregistre un job d'import et retourne son ID (les tokens ne transitent pas par l'URL)."""
    body = request.json or {}
    required = ["ds_token", "grist_token", "doc_id", "demarche_number", "selected_labels"]
    if not all(body.get(k) for k in required):
        return jsonify({"error": "Paramètres manquants"}), 400

    job = {
        "ds_token": body["ds_token"],
        "grist_token": body["grist_token"],
        "doc_id": body["doc_id"],
        "demarche_number": int(body["demarche_number"]),
        "on_duplicate": body.get("on_duplicate") if body.get("on_duplicate") in DUPLICATE_MODES else "skip",
        "selected_labels": list(body["selected_labels"]),
        "states": _parse_states(body.get("states")),
        "groupe_numbers": _parse_groupes(body.get("groupe_numbers")),
        "options": _read_options(body),
        # En-têtes du fichier d'aperçu, par champ : référence pour les fichiers sans en-tête
        "templates": {k: [str(h) for h in v][:200] for k, v in (body.get("templates") or {}).items()
                      if isinstance(v, list)},
        # Profil choisi par champ ({label: nom du profil}) ; relu dans Grist au lancement de l'import
        "profiles": {str(k): str(v) for k, v in (body.get("profiles") or {}).items() if v},
        "created": time.time(),
    }
    job_id = secrets.token_urlsafe(16)
    with JOBS_LOCK:
        now = time.time()
        for k in [k for k, j in JOBS.items() if now - j["created"] > JOB_TTL]:
            del JOBS[k]
        JOBS[job_id] = job
    return jsonify({"job_id": job_id})


@app.route("/api/import-stream")
def import_stream():
    """SSE : importe les champs PJ sélectionnés pour tous les dossiers."""
    with JOBS_LOCK:
        job = JOBS.pop(request.args.get("job", ""), None)
    if not job:
        return jsonify({"error": "Import inconnu ou expiré"}), 404

    ds_token, grist_token, doc_id = job["ds_token"], job["grist_token"], job["doc_id"]
    on_duplicate, labels = job["on_duplicate"], job["selected_labels"]

    def generate():
        tables = unique_table_names(labels)          # label → ID de table (réel une fois connu)
        exists = {lab: False for lab in labels}
        colmap = {lab: {} for lab in labels}         # label → {id voulu: id réel}
        registries = {lab: ColumnRegistry() for lab in labels}
        known_cols = {lab: set() for lab in labels}     # colonnes de données de la table Grist
        col_types = {lab: {} for lab in labels}         # id réel → type Grist
        existing = {lab: {} for lab in labels}          # n° de dossier → row IDs déjà dans Grist
        stats = {lab: {"imported": 0, "skipped": 0, "errors": 0} for lab in labels}
        # Écritures en attente par table : [{"step", "num", "records", "old_ids"}]
        buffers = {lab: [] for lab in labels}
        last_flush = {lab: time.monotonic() for lab in labels}
        pool = ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS)
        window = deque()   # dossiers lus en avance, PJ en cours de téléchargement
        # Passe à True si le serveur de fichiers refuse les téléchargements simultanés
        serial = {"on": DOWNLOAD_WORKERS == 1}
        profils = {}       # label → Profil (champs importés selon un profil)
        step = 0

        def ev(type_, lab, step_, num, **kw):
            return sse({"type": type_, "step": step_, "dossier": num, "label": lab, "table": tables[lab], **kw})

        def write(lab, entries):
            """Une insertion pour plusieurs dossiers, puis suppression des anciennes lignes (mode Remplacer)."""
            keys = set().union(*(r.keys() for e in entries for r in e["records"]))
            rows = [{k: r.get(k) for k in keys} for e in entries for r in e["records"]]
            add_rows(doc_id, tables[lab], rows, grist_token)
            old_ids = [i for e in entries for i in e["old_ids"]]
            if old_ids:
                delete_rows(doc_id, tables[lab], old_ids, grist_token)

        def flush(lab):
            """
            Écrit les dossiers en attente de la table. Le lot tient en une requête (≤ BATCH_SIZE lignes) :
            en cas d'échec rien n'est écrit, et chaque dossier est retenté seul pour isoler le fautif.
            """
            buf, buffers[lab] = buffers[lab], []
            last_flush[lab] = time.monotonic()
            if not buf:
                return
            try:
                write(lab, buf)
                done = [(e, None) for e in buf]
            except (requests.RequestException, RuntimeError, ValueError, TypeError) as e:
                if len(buf) == 1:
                    done = [(buf[0], e)]
                else:
                    done = []
                    for entry in buf:
                        try:
                            write(lab, [entry])
                            done.append((entry, None))
                        except (requests.RequestException, RuntimeError, ValueError, TypeError) as e2:
                            done.append((entry, e2))
            for entry, err in done:
                if err is None:
                    stats[lab]["imported"] += 1
                    yield ev("imported", lab, entry["step"], entry["num"], rows=len(entry["records"]),
                             replaced=bool(entry["old_ids"]), warnings=entry.get("warnings") or [])
                else:
                    stats[lab]["errors"] += 1
                    yield ev("error", lab, entry["step"], entry["num"], msg=str(err))

        def enqueue(step_, num, fields):
            """Décide quoi importer pour ce dossier et lance le téléchargement de ses PJ."""
            jobs = {}
            for lab in labels:
                files = fields.get(lab, [])
                if not files:
                    jobs[lab] = ("skip", "no_files")
                elif on_duplicate == "skip" and num in existing[lab]:
                    jobs[lab] = ("skip", "duplicate")   # rien à télécharger
                else:
                    jobs[lab] = ("files", [(f, None if serial["on"] else pool.submit(download_file, f["url"], ds_token, 1))
                                           for f in files])
            window.append((step_, num, jobs))

        def process(step_, num, jobs):
            """Lit les PJ téléchargées d'un dossier et met ses lignes en attente d'écriture."""
            yield sse({"type": "progress", "step": step_, "dossier": num})
            for lab in labels:
                what, data = jobs[lab]
                if what == "skip":
                    stats[lab]["skipped"] += 1
                    yield ev("skip", lab, step_, num, reason=data)
                    continue

                # Lecture des fichiers (téléchargés en parallèle ; à défaut, un par un ici)
                warnings = []
                try:
                    reg = registries[lab]
                    contents = []
                    for f, fut in data:
                        content = None
                        if fut is not None:
                            try:
                                content = fut.result()
                            except ConnectionError:
                                if not serial["on"]:
                                    serial["on"] = True
                                    yield sse({"type": "info", "msg": "Connexions simultanées coupées vers le "
                                               "serveur de fichiers DN (réseau ou serveur) : passage au téléchargement "
                                               "un par un. Réduisez DOWNLOAD_WORKERS si ce message revient."})
                        if content is None:
                            content = download_file(f["url"], ds_token)
                        contents.append(content)
                    if lab in profils:
                        dfs, types = [], {}
                        for (f, _), c in zip(data, contents, strict=True):
                            df, infos = profile_to_df(f, num, profils[lab], job["options"], c)
                            dfs.append(df)
                            types = infos["types"]
                            warnings += [f"{(f.get('filename') or '').strip()} : {w}" if len(data) > 1 else w
                                         for w in infos["warnings"]]
                    else:
                        dfs = [file_to_df(f, ds_token, num, reg, job["options"], content=c)
                               for (f, _), c in zip(data, contents, strict=True)]
                    merged = pd.concat(dfs, ignore_index=True) if len(dfs) > 1 else dfs[0]
                    if merged.empty:
                        stats[lab]["skipped"] += 1
                        yield ev("skip", lab, step_, num, reason="no_rows", warnings=warnings)
                        continue
                except Exception as e:  # noqa: BLE001 — fichier usager : toute erreur de lecture est isolée au dossier
                    stats[lab]["errors"] += 1
                    yield ev("error", lab, step_, num, msg=f"Lecture fichier : {e}")
                    continue

                # Table et colonnes : toute modification de structure écrit d'abord les lignes en attente
                try:
                    if lab in profils:
                        # Types et libellés imposés par le profil
                        p = profils[lab]
                        labels_p = {c.cible: c.libelle or c.cible for c in p.colonnes}
                        columns = [{"id": col, "fields": {"label": labels_p.get(col, col), "type": types[col]}}
                                   for col in merged.columns]
                    else:
                        columns = build_columns(merged, reg.labels)
                    if not exists[lab]:
                        yield from flush(lab)
                        tables[lab] = create_table(doc_id, tables[lab], columns, grist_token)
                        exists[lab] = True
                    if set(merged.columns) - colmap[lab].keys():
                        yield from flush(lab)
                        colmap[lab].update(ensure_columns(doc_id, tables[lab], columns, grist_token))
                        grist_cols = list_columns(doc_id, tables[lab], grist_token)
                        known_cols[lab] = data_columns(grist_cols)
                        col_types[lab] = column_types(grist_cols)
                    # Texte (« 2A », « 01 ») attendu dans une colonne créée numérique : passage en Texte.
                    # Jamais avec un profil : la table peut appartenir à un autre outil (ex. OTP).
                    to_text = [] if lab in profils else [colmap[lab].get(c["id"], c["id"]) for c in columns
                               if c["fields"]["type"] == "Text"
                               and col_types[lab].get(colmap[lab].get(c["id"], c["id"])) in NUMERIC_TYPES]
                    if to_text:
                        yield from flush(lab)
                        convert_columns_to_text(doc_id, tables[lab], to_text, grist_token)
                        col_types[lab].update(dict.fromkeys(to_text, "Text"))
                        print(f"[Grist] {tables[lab]} : colonnes passées en Texte : {', '.join(to_text)}")
                except (requests.RequestException, KeyError, IndexError, ValueError, TypeError, RuntimeError) as e:
                    traceback.print_exc()
                    stats[lab]["errors"] += 1
                    yield ev("error", lab, step_, num, msg=f"Table / colonnes : {e}")
                    continue

                try:
                    records = df_to_records(merged, colmap[lab], all_cols=known_cols[lab],
                                            target_types=col_types[lab])
                except (ValueError, TypeError) as e:
                    stats[lab]["errors"] += 1
                    yield ev("error", lab, step_, num, msg=str(e))
                    continue
                old_ids = existing[lab].get(num, []) if on_duplicate == "update" else []

                # Mise en attente : le lot est écrit dès qu'il atteindrait BATCH_SIZE lignes
                pending = sum(len(e["records"]) for e in buffers[lab])
                if pending and pending + len(records) > BATCH_SIZE:
                    yield from flush(lab)
                buffers[lab].append({"step": step_, "num": num, "records": records, "old_ids": old_ids,
                                     "warnings": warnings})
                if (sum(len(e["records"]) for e in buffers[lab]) >= BATCH_SIZE
                        or time.monotonic() - last_flush[lab] >= FLUSH_SECONDS):
                    yield from flush(lab)

        try:
            # Profils : relus dans Grist (la table cible remplace le nom de table par défaut)
            if job["profiles"]:
                loaded, _ = load_profiles(doc_id, grist_token)
                for lab, nom in job["profiles"].items():
                    if lab not in labels:
                        continue
                    if nom not in loaded:
                        raise ValueError(f"profil « {nom} » introuvable dans le document Grist")
                    profils[lab] = loaded[nom]
                    tables[lab] = loaded[nom].table_cible
            existing_tables = list_tables(doc_id, grist_token)
            for lab in labels:
                real = find_table(tables[lab], existing_tables)
                if real:
                    tables[lab], exists[lab] = real, True
                    # Les en-têtes déjà présents dans Grist gardent leur colonne
                    grist_cols = list_columns(doc_id, real, grist_token)
                    registries[lab].seed(grist_cols)
                    known_cols[lab] = data_columns(grist_cols)
                    col_types[lab] = column_types(grist_cols)
                    # Doublons : tous les n° de dossier déjà importés, en une requête
                    if on_duplicate != "append":
                        existing[lab] = existing_dossiers(doc_id, real, grist_token)
            for lab in labels:
                registries[lab].seed_headers(job["templates"].get(lab, []))

            for kind, payload in iter_dossiers(job["demarche_number"], ds_token,
                                               states=job["states"], groupe_numbers=job["groupe_numbers"]):
                if kind == "meta":
                    yield sse({"type": "meta", "title": payload["title"],
                               "tables": [{"label": lb, "table": tables[lb]} for lb in labels]})
                elif kind == "count":
                    yield sse({"type": "count", "total": payload["total"]})
                elif kind == "dossier":
                    step += 1
                    enqueue(step, payload["number"], payload["fields"])
                    if len(window) >= PREFETCH:
                        yield from process(*window.popleft())
                elif kind == "done":
                    while window:
                        yield from process(*window.popleft())
                    for lab in labels:
                        yield from flush(lab)
                    yield sse({"type": "done", "total": payload["total"], "stats": stats})
                    return

        except Exception as e:  # noqa: BLE001 — dernier filet : le flux SSE doit signaler l'échec au navigateur
            traceback.print_exc()
            # Les dossiers déjà lus et en attente sont écrits avant de signaler l'échec
            for lab in labels:
                try:
                    yield from flush(lab)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
            yield sse({"type": "fatal", "msg": str(e)})
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            # Navigateur déconnecté en cours d'import : les lignes déjà lues sont tout de même écrites
            for lab in labels:
                if buffers[lab]:
                    try:
                        write(lab, buffers[lab])
                    except Exception:  # noqa: BLE001
                        traceback.print_exc()

    return Response(stream_with_context(generate()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG") == "1", port=int(os.getenv("PORT", "5000")), threaded=True)
