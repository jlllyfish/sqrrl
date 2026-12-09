"""
Lecture robuste des tableurs déposés par les usagers.

Cas gérés :
- en-têtes écrits différemment d'un fichier à l'autre (retours à la ligne, espaces insécables,
  ponctuation) → rapprochés par une clé canonique ;
- colonnes répétées côte à côte (l'usager recopie le bloc d'en-têtes au lieu d'ajouter des lignes)
  → les blocs sont empilés les uns sous les autres ;
- colonnes et lignes vides, lignes vides en tête de feuille ;
- nombres entiers devenus flottants à cause des cellules vides (64120051.0 → 64120051).
"""
import csv
import io
import re
import unicodedata

import pandas as pd
from pandas.api import types as pt

from utils import RESERVED_COL_IDS, sanitize_col

MAX_ID_LEN = 40
TECH_COLS = {"dossier_number", "source_filename"}


def clean_header(h) -> str:
    """Normalise les espaces (retours à la ligne, insécables…) d'un en-tête."""
    if h is None or (isinstance(h, float) and pd.isna(h)):
        return ""
    return re.sub(r"\s+", " ", str(h).replace(" ", " ")).strip()


def canon(h) -> str:
    """Clé de rapprochement : minuscules, sans accents ni ponctuation ni espaces."""
    s = unicodedata.normalize("NFD", clean_header(h))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return "".join(c for c in s.lower() if c.isascii() and c.isalnum())


def short_name(raw_header: str) -> str:
    """Nom court pour l'ID : 1re ligne de l'en-tête, sans la partie entre parenthèses."""
    first = str(raw_header).split("\n")[0].split("(")[0]
    return clean_header(first)


MIN_PREFIX = 8


def match_key(key: str, keys) -> str | None:
    """
    Clé connue correspondant à `key` : identique, ou l'une est le début de l'autre
    (« Numéro d'identification » ↔ « Numéro d'identification (10 chiffres, sans espace) »).
    """
    if key in keys:
        return key
    if len(key) < MIN_PREFIX:
        return None
    candidates = [k for k in keys if len(k) >= MIN_PREFIX and _is_prefix_match(key, k)]
    return max(candidates, key=len) if candidates else None


def _is_prefix_match(a: str, b: str) -> bool:
    """
    L'une des clés commence par l'autre, sans couper un nombre : « colonne1 » ne correspond pas
    à « colonne10 », ni « question2 » à « question2b » (numérotations distinctes).
    """
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if not long_.startswith(short):
        return False
    nxt = long_[len(short):len(short) + 1]
    return not (short[-1].isdigit() and nxt.isalnum())


def _compact(v):
    return re.sub(r"\s+", "", v) if isinstance(v, str) else v


def _strip(v):
    return re.sub(r"[  ]+", " ", v).strip() if isinstance(v, str) else v


def _decode(content: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("Encodage non reconnu")


DELIMITERS = (";", ",", "\t", "|")


def _guess_delimiter(text: str) -> str:
    """Séparateur le plus régulier sur les 20 premières lignes non vides (une ligne de titre ne trompe pas)."""
    lines = [ln for ln in text.splitlines() if ln.strip()][:20]

    def score(d):
        counts = sorted(ln.count(d) for ln in lines)
        return counts[len(counts) // 2] if counts else 0   # médiane

    best = max(DELIMITERS, key=score)
    return best if score(best) > 0 else ","


def _read_delimited(text: str, delimiter: str) -> pd.DataFrame:
    """Texte délimité : une ligne = un enregistrement ; lignes de longueur différente complétées."""
    rows = [[c if c.strip() else None for c in r] for r in csv.reader(io.StringIO(text), delimiter=delimiter)]
    width = max(map(len, rows), default=0)
    return pd.DataFrame([r + [None] * (width - len(r)) for r in rows], dtype=object)


def read_raw(content: bytes, kind: str) -> pd.DataFrame:
    if kind == "txt":
        text = _decode(content)
        # .txt tabulé (ex. SLS) ; sinon séparateur détecté comme pour un CSV
        return _read_delimited(text, "\t" if "\t" in text else _guess_delimiter(text))
    if kind == "csv":
        text = _decode(content)
        return _read_delimited(text, _guess_delimiter(text))
    return pd.read_excel(io.BytesIO(content), header=None, engine="odf" if kind == "ods" else None)


# Nombre décimal à la française : « 59388,570 », « -0,5 »
_DEC_COMMA_RE = re.compile(r"^-?\d+,\d+$")


def _to_number(s: pd.Series) -> pd.Series:
    """Conversion numérique tolérant la virgule décimale (valeurs non convertibles → NaN)."""
    num = pd.to_numeric(s, errors="coerce")
    if num.notna().sum() < s.notna().sum():
        dotted = s.map(lambda v: v.replace(",", ".") if isinstance(v, str) and _DEC_COMMA_RE.match(v) else v)
        num = pd.to_numeric(dotted, errors="coerce")
    return num


# Valeur « de donnée » plutôt que d'en-tête : nombre, date, ou code type AB1234567890 / 64 120 051
_DATA_RE = re.compile(r"^([A-Z]{2}\s?)?\d[\d\s.,/:-]{3,}$")
HEADER_SCAN_ROWS = 15


_NUM_RE = re.compile(r"^-?\d+([.,]\d+)?$")


def _is_data(v) -> bool:
    if isinstance(v, (int, float, pd.Timestamp)) and not isinstance(v, bool):
        return True
    # Nombre écrit en texte, même court (« 0 », « 13 », « 448,771 ») : fichiers texte lus sans typage
    return isinstance(v, str) and bool(_DATA_RE.match(v.strip()) or _NUM_RE.match(v.strip()))


def detect_header(raw: pd.DataFrame, known_headers: list[str] | None = None) -> tuple[int | None, int]:
    """
    Repère la ligne d'en-tête parmi les premières lignes :
    - ignore les lignes de titre (une seule cellule remplie, ex. « LISTE DES INSCRITS ») ;
    - privilégie une ligne qui reprend des en-têtes déjà connus pour cette table ;
    - si la 1re ligne exploitable contient surtout des données, le fichier n'a pas d'en-tête.
    Retourne (index de la ligne d'en-tête ou None, index de la 1re ligne de données).
    """
    known = {canon(h) for h in known_headers or []}
    ncols = raw.shape[1]
    first_candidate = None
    for i in range(min(HEADER_SCAN_ROWS, len(raw))):
        cells = [v for v in raw.iloc[i] if not pd.isna(v)]
        if len(cells) < min(2, ncols):
            continue  # titre ou ligne quasi vide
        hits = sum(match_key(canon(c), known) is not None for c in cells if isinstance(c, str))
        if known and hits >= max(1, len(cells) // 2):
            return i, i + 1
        if first_candidate is None:
            first_candidate = i
            if sum(_is_data(c) for c in cells) >= len(cells) / 2:
                break  # la 1re ligne exploitable est déjà une ligne de données
            if not known:
                return i, i + 1
    if first_candidate is None:
        return None, 0
    cells = [v for v in raw.iloc[first_candidate] if not pd.isna(v)]
    if sum(_is_data(c) for c in cells) >= len(cells) / 2:
        return None, first_candidate
    return first_candidate, first_candidate + 1


def read_table(content: bytes, kind: str, compact_text: bool = False,
               require_first_col: bool = True, known_headers: list[str] | None = None) -> pd.DataFrame:
    """
    Lit la première feuille et retourne un DataFrame aux en-têtes nettoyés, blocs répétés empilés.
    `require_first_col` : ignore les lignes dont la 1re colonne est vide (totaux, notes…).
    `known_headers` : en-têtes déjà présents dans la table, pour repérer la bonne ligne d'en-tête
    et nommer les colonnes d'un fichier sans en-tête (dans l'ordre).
    """
    raw = read_raw(content, kind)
    raw = raw.dropna(how="all").dropna(axis=1, how="all").reset_index(drop=True)
    if raw.empty:
        return pd.DataFrame()
    raw.columns = range(raw.shape[1])

    header_row, data_start = detect_header(raw, known_headers)
    if header_row is None:
        known = list(known_headers or [])
        raw_headers = [known[i] if i < len(known) else "" for i in range(raw.shape[1])]
    else:
        raw_headers = ["" if pd.isna(v) else str(v) for v in raw.iloc[header_row]]
    headers = [clean_header(h) or f"Colonne {i + 1}" for i, h in enumerate(raw_headers)]
    body = raw.iloc[data_start:].reset_index(drop=True)
    body.columns = range(len(headers))

    # Occurrence de chaque en-tête : 0 pour la 1re fois, 1 pour la 2e…
    seen, occ = {}, []
    for h in headers:
        k = canon(h)
        occ.append(seen.get(k, 0))
        seen[k] = seen.get(k, 0) + 1

    first_header, short = {}, {}  # clé canonique → libellé / nom court de la 1re occurrence
    for h, rh in zip(headers, raw_headers, strict=True):
        first_header.setdefault(canon(h), h)
        short.setdefault(h, short_name(rh) or h)

    blocks = []
    for b in range(max(occ) + 1):
        idx = [i for i, o in enumerate(occ) if o == b]
        part = body[idx].copy()
        part.columns = [first_header[canon(headers[i])] for i in idx]
        blocks.append(part)
    df = pd.concat(blocks, ignore_index=True) if len(blocks) > 1 else blocks[0]
    df = df.dropna(how="all")
    if require_first_col and len(df.columns):
        df = df[df.iloc[:, 0].notna()]
    df = df.reset_index(drop=True)

    # Nettoyage des textes puis typage
    df = df.apply(lambda s: s.map(_compact if compact_text else _strip))
    df = df.replace("", None).infer_objects()
    for col in df.columns:
        s = df[col]
        # Texte entièrement numérique → nombre, sauf codes à zéro initial (ex. code postal « 01000 »)
        # (pandas ≥ 3 type les textes en « str » et non plus en « object »)
        is_text = pt.is_object_dtype(s) or pt.is_string_dtype(s)
        if is_text and not s.map(lambda v: isinstance(v, str) and bool(re.match(r"^0\d", v))).any():
            num = _to_number(s)
            if num.notna().sum() == s.notna().sum() and s.notna().any():
                s = num
        if pt.is_float_dtype(s):
            non_null = s.dropna()
            if not non_null.empty and (non_null == non_null.round()).all() and non_null.abs().max() < 2**53:
                s = s.astype("Int64")
        df[col] = s
    df.attrs["short_names"] = short
    df.attrs["header_row"] = header_row
    return df


class ColumnRegistry:
    """
    Attribue un ID de colonne Grist stable à chaque en-tête, par table.
    Deux en-têtes de même clé canonique reçoivent le même ID, quel que soit le fichier.
    """

    def __init__(self):
        self.by_key: dict[str, str] = {}
        self.labels: dict[str, str] = {}
        self.used = set(RESERVED_COL_IDS)

    def seed(self, grist_columns: list[dict]):
        """Pré-remplit avec les colonnes existantes d'une table Grist."""
        for c in grist_columns:
            cid = c["id"]
            label = (c.get("fields") or {}).get("label") or cid
            self.by_key.setdefault(canon(label), cid)
            self.by_key.setdefault(canon(cid), cid)
            self.labels.setdefault(cid, label)
            self.used.add(cid.lower())

    def seed_headers(self, headers: list[str]):
        """Pré-remplit avec des en-têtes de référence (ex. ceux du fichier montré en aperçu)."""
        for h in headers or []:
            if clean_header(h):
                self.id_for(h, short_name(h))

    def known_headers(self) -> list[str]:
        """Libellés des colonnes métier connues, dans l'ordre (sans dossier_number / source_filename)."""
        return [lb for cid, lb in self.labels.items() if cid not in TECH_COLS]

    def id_for(self, header: str, short: str | None = None) -> str:
        key = canon(header) or "colonne"
        found = match_key(key, self.by_key)
        if found:
            self.by_key[key] = self.by_key[found]
            return self.by_key[found]
        base = re.sub(r"_+", "_", sanitize_col(short or header))
        if len(base) > MAX_ID_LEN:
            cut = base[:MAX_ID_LEN]
            base = cut.rsplit("_", 1)[0] if "_" in cut[10:] else cut
        base = base.strip("_") or "col"
        cid, i = base, 2
        while cid.lower() in self.used:
            cid = f"{base}_{i}"
            i += 1
        self.used.add(cid.lower())
        self.by_key[key] = cid
        self.labels[cid] = clean_header(header)
        return cid

    def apply(self, df: pd.DataFrame) -> pd.DataFrame:
        """Renomme les colonnes du DataFrame avec leurs IDs (fusionne les éventuels doublons)."""
        short = df.attrs.get("short_names", {})
        ids = [self.id_for(c, short.get(c)) for c in df.columns]
        out = pd.DataFrame(index=df.index)
        for cid, col in zip(ids, df.columns, strict=True):
            out[cid] = df[col] if cid not in out else out[cid].combine_first(df[col])
        return out
