import datetime as dt
import json
import math
import os

import pandas as pd
import requests
from dotenv import load_dotenv
from pandas.api import types as pt

load_dotenv()

GRIST_BASE_URL = os.getenv("GRIST_BASE_URL", "https://grist.numerique.gouv.fr").rstrip("/").removesuffix("/api")
GRIST_TZ = os.getenv("GRIST_TZ", "Europe/Paris")
BATCH_SIZE = 500
TIMEOUT = 60


def _session() -> requests.Session:
    """Session HTTP partagée : connexions réutilisées (pas de négociation TLS à chaque appel)."""
    s = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=16)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


_http = _session()


def _headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def _url(doc_id: str, *parts: str) -> str:
    return f"{GRIST_BASE_URL}/api/docs/{doc_id}/" + "/".join(parts)


def _chunks(items: list, size: int = BATCH_SIZE):
    for i in range(0, len(items), size):
        yield items[i:i + size]


SQL_PAGE = 10000


def _sql_rows(doc_id: str, table_id: str, col_ids: list[str], api_key: str,
              where: str = "") -> list[dict] | None:
    """
    Lit seulement `id` et les colonnes demandées via l'endpoint SQL (lecture seule), par pages
    triées par id : chaque requête reste courte et tient sous le délai SQL du serveur Grist
    (1 s par défaut, qu'un client peut réduire mais pas allonger). `where` : condition SQL en plus.
    None si l'endpoint refuse (SQL indisponible, colonne absente…).
    """
    cols = ", ".join(f'"{c}"' for c in col_ids)
    cond = f" AND ({where})" if where else ""
    query = f'SELECT id, {cols} FROM "{table_id}" WHERE id > ?{cond} ORDER BY id LIMIT ?'
    rows, last = [], 0
    while True:
        r = _http.post(_url(doc_id, "sql"), headers=_headers(api_key), timeout=TIMEOUT,
                       json={"sql": query, "args": [last, SQL_PAGE]})
        if not r.ok:
            return None
        page = [rec.get("fields") or {} for rec in r.json().get("records", [])]
        rows.extend(page)
        if len(page) < SQL_PAGE:
            return rows
        last = page[-1]["id"]


# ── Document ──────────────────────────────────────────────────────────────────

def get_doc(doc_id: str, api_key: str) -> dict:
    """Nom du document et liste de ses tables (vérifie au passage token et ID)."""
    r = _http.get(f"{GRIST_BASE_URL}/api/docs/{doc_id}", headers=_headers(api_key), timeout=TIMEOUT)
    if r.status_code in (401, 403):
        raise PermissionError("Token Grist refusé ou sans accès à ce document")
    if r.status_code == 404:
        raise LookupError("Document introuvable : vérifiez l'ID")
    r.raise_for_status()
    return {"name": r.json().get("name", ""), "tables": list_tables(doc_id, api_key)}


# ── Tables ────────────────────────────────────────────────────────────────────

def list_tables(doc_id: str, api_key: str) -> list[str]:
    r = _http.get(_url(doc_id, "tables"), headers=_headers(api_key), timeout=TIMEOUT)
    r.raise_for_status()
    return [t["id"] for t in r.json().get("tables", [])]


def find_table(table_name: str, existing: list[str]) -> str | None:
    """Retrouve l'ID réel d'une table, sans tenir compte de la casse."""
    for t in existing:
        if t.lower() == table_name.lower():
            return t
    return None


def create_table(doc_id: str, table_name: str, columns: list[dict], api_key: str) -> str:
    """Crée une table et retourne son ID réel (Grist peut le modifier)."""
    payload = {"tables": [{"id": table_name, "columns": columns}]}
    r = _http.post(_url(doc_id, "tables"), json=payload, headers=_headers(api_key), timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()["tables"][0]["id"]


# ── Colonnes ──────────────────────────────────────────────────────────────────

def list_columns(doc_id: str, table_id: str, api_key: str) -> list[dict]:
    r = _http.get(_url(doc_id, "tables", table_id, "columns"), headers=_headers(api_key), timeout=TIMEOUT)
    r.raise_for_status()
    return r.json().get("columns", [])


def ensure_columns(doc_id: str, table_id: str, columns: list[dict],
                   api_key: str) -> tuple[dict[str, str], list[dict]]:
    """
    Vérifie que les colonnes existent dans la table, crée les manquantes.
    Retourne ({id voulu: id réel Grist}, colonnes de la table au format list_columns) : la liste
    lue au départ complétée des colonnes créées, sans relire la table.
    """
    existing = list_columns(doc_id, table_id, api_key)
    all_cols = list(existing)
    by_id = {c["id"]: c["id"] for c in existing}
    by_label = {(c.get("fields") or {}).get("label"): c["id"] for c in existing}

    mapping, missing = {}, []
    for col in columns:
        if col["id"] in by_id:
            mapping[col["id"]] = col["id"]
        elif col["fields"]["label"] in by_label:
            mapping[col["id"]] = by_label[col["fields"]["label"]]
        else:
            missing.append(col)

    if missing:
        r = _http.post(
            _url(doc_id, "tables", table_id, "columns"),
            json={"columns": missing}, headers=_headers(api_key), timeout=TIMEOUT,
        )
        r.raise_for_status()
        for col, created in zip(missing, r.json().get("columns", []), strict=False):
            mapping[col["id"]] = created["id"]
            all_cols.append({"id": created["id"], "fields": {**col["fields"], "isFormula": False}})
    return mapping, all_cols


NUMERIC_TYPES = ("Int", "Numeric")


def data_columns(columns: list[dict]) -> set[str]:
    """IDs des colonnes de données (hors colonnes formules et colonnes vides), depuis list_columns."""
    return {c["id"] for c in columns if not (c.get("fields") or {}).get("isFormula")}


def column_types(columns: list[dict]) -> dict[str, str]:
    """{id de colonne: type Grist} depuis le résultat de list_columns."""
    return {c["id"]: (c.get("fields") or {}).get("type", "Any") for c in columns}


def convert_columns_to_text(doc_id: str, table_id: str, col_ids: list[str], api_key: str) -> None:
    """
    Passe des colonnes numériques en Texte et réécrit leurs valeurs en texte propre (13 → « 13 »),
    pour qu'elles acceptent ensuite des codes comme « 2A », « 1bis » ou « 01 » sans les altérer.
    """
    # Seules les colonnes converties sont lues (SQL) ; à défaut, toute la table
    rows = _sql_rows(doc_id, table_id, col_ids, api_key)
    if rows is None:
        rows = [{**(rec.get("fields") or {}), "id": rec["id"]} for rec in get_records(doc_id, table_id, api_key)]

    r = _http.patch(_url(doc_id, "tables", table_id, "columns"), headers=_headers(api_key), timeout=TIMEOUT,
                       json={"columns": [{"id": c, "fields": {"type": "Text"}} for c in col_ids]})
    r.raise_for_status()

    updates = []
    for row in rows:
        fields = {c: to_cell(row.get(c), "Text") for c in col_ids if row.get(c) is not None}
        if fields:
            updates.append({"id": row["id"], "fields": fields})
    for chunk in _chunks(updates):
        r = _http.patch(_url(doc_id, "tables", table_id, "records"), json={"records": chunk},
                           headers=_headers(api_key), timeout=TIMEOUT)
        if not r.ok:
            raise RuntimeError(f"Grist {r.status_code} : {r.text[:300]}")


# ── Lignes ────────────────────────────────────────────────────────────────────

def get_records(doc_id: str, table_id: str, api_key: str) -> list[dict]:
    """Toutes les lignes d'une table : [{"id", "fields"}]."""
    r = _http.get(_url(doc_id, "tables", table_id, "records"), headers=_headers(api_key), timeout=TIMEOUT)
    r.raise_for_status()
    return r.json().get("records", [])


def existing_dossiers(doc_id: str, table_id: str, api_key: str) -> dict[int, list[int]]:
    """
    {n° de dossier: [row IDs]} des lignes **écrites par Sqrrl** (`source_filename` rempli), en une requête.
    Les autres lignes de la table (ex. celles d'OTP dans une table partagée) ne comptent pas comme
    doublons et ne sont jamais supprimées en mode Remplacer.
    Endpoint SQL (2 colonnes lues, par pages pour rester sous son délai), à défaut la liste
    complète des lignes.
    """
    out: dict[int, list[int]] = {}

    def add(row_id, num):
        try:
            out.setdefault(int(float(str(num).strip())), []).append(row_id)
        except (TypeError, ValueError):
            pass  # cellule vide ou en erreur

    rows = _sql_rows(doc_id, table_id, ["dossier_number"], api_key,
                     where="source_filename IS NOT NULL AND source_filename != ''")
    if rows is not None:
        for f in rows:
            add(f.get("id"), f.get("dossier_number"))
        return out
    # SQL indisponible, ou colonne source_filename absente (aucune ligne Sqrrl)
    r = _http.get(_url(doc_id, "tables", table_id, "records"), headers=_headers(api_key), timeout=TIMEOUT)
    if r.status_code == 404:
        return out
    r.raise_for_status()
    for rec in r.json().get("records", []):
        f = rec.get("fields") or {}
        if f.get("source_filename"):
            add(rec["id"], f.get("dossier_number"))
    return out


def delete_rows(doc_id: str, table_id: str, row_ids: list[int], api_key: str) -> None:
    for chunk in _chunks(row_ids):
        r = _http.post(_url(doc_id, "tables", table_id, "data", "delete"), json=chunk,
                          headers=_headers(api_key), timeout=TIMEOUT)
        r.raise_for_status()


def add_rows(doc_id: str, table_id: str, records: list[dict], api_key: str) -> None:
    """Insère des lignes par lots."""
    for chunk in _chunks(records):
        payload = {"records": [{"fields": row} for row in chunk]}
        r = _http.post(_url(doc_id, "tables", table_id, "records"), json=payload,
                          headers=_headers(api_key), timeout=TIMEOUT)
        if not r.ok:
            raise RuntimeError(f"Grist {r.status_code} : {r.text[:300]}")


# ── Types et valeurs ──────────────────────────────────────────────────────────

def infer_grist_type(series: pd.Series) -> str:
    if pt.is_bool_dtype(series):
        return "Bool"
    if pt.is_integer_dtype(series):
        return "Int"
    if pt.is_float_dtype(series):
        return "Numeric"
    if pt.is_datetime64_any_dtype(series):
        non_null = series.dropna()
        if non_null.empty or (non_null.dt.normalize() == non_null).all():
            return "Date"
        return f"DateTime:{GRIST_TZ}"
    return "Text"


def to_cell(v, grist_type: str = "Text"):
    """Convertit une valeur pandas en valeur acceptée par l'API Grist."""
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass

    if isinstance(v, (pd.Timestamp, dt.datetime, dt.date)):
        ts = pd.Timestamp(v)
        if grist_type == "Date":
            # Grist : secondes depuis l'epoch, minuit UTC
            ts = ts.tz_convert(None) if ts.tz is not None else ts
            return int(ts.normalize().tz_localize("UTC").timestamp())
        if grist_type.startswith("DateTime"):
            if ts.tz is None:
                ts = ts.tz_localize(GRIST_TZ, ambiguous=False, nonexistent="shift_forward")
            return ts.timestamp()
        return ts.isoformat()

    if hasattr(v, "item"):  # types numpy
        v = v.item()
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if hasattr(v, "isoformat"):  # datetime.time…
        return v.isoformat()
    if grist_type == "Text" and not isinstance(v, str):
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        return str(v)
    return v


def build_columns(df: pd.DataFrame, labels: dict[str, str]) -> list[dict]:
    """Colonnes Grist depuis un DataFrame dont les colonnes sont déjà des IDs nettoyés."""
    return [
        {"id": col, "fields": {"label": labels.get(col, col), "type": infer_grist_type(df[col])}}
        for col in df.columns
    ]


def df_to_records(df: pd.DataFrame, colmap: dict[str, str] | None = None,
                  all_cols=(), target_types: dict[str, str] | None = None) -> list[dict]:
    """
    Lignes prêtes pour Grist. Les colonnes de la table absentes du fichier (`all_cols`) sont
    envoyées vides : sans cela, Grist y met la valeur par défaut (0 pour une colonne numérique).
    `target_types` : types des colonnes Grist ; chaque valeur est envoyée au type de sa colonne
    (13 → « 13 » dans une colonne Texte), à défaut au type déduit du fichier.
    """
    keys = [(colmap or {}).get(c, c) for c in df.columns]
    types = {c: (target_types or {}).get(k) or infer_grist_type(df[c])
             for c, k in zip(df.columns, keys, strict=True)}
    empty = {c: None for c in all_cols if c not in keys and c not in ("id", "manualSort")}
    return [
        {**empty, **{k: to_cell(v, types[c]) for k, c, v in zip(keys, df.columns, row, strict=True)}}
        for row in df.itertuples(index=False, name=None)
    ]
