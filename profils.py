"""
Profils d'import : correspondance entre les colonnes d'un fichier et les colonnes d'une table Grist,
pour les cas d'usage où le fichier a un format fixe (ex. fichiers d'import de l'enquête SLS).

Les profils ne sont pas dans le code : ils sont lus dans deux tables du document Grist cible.
Sans ces tables, Sqrrl fonctionne comme avant.

    Sqrrl_Profils            une ligne par profil
      nom                    « SLS 2027 »
      champ_pj               libellé du champ PJ DN auquel le profil est proposé d'office (facultatif)
      table_cible            table Grist où écrire (créée si absente)
      entete                 le fichier a une ligne d'en-tête (case à cocher ; non cochée : positions seules)
      nb_colonnes            nombre de colonnes attendu par ligne (facultatif) : les autres lignes sont écartées

    Sqrrl_Profils_Colonnes   une ligne par colonne à importer
      profil                 nom du profil (texte, ou référence vers Sqrrl_Profils)
      source                 position dans le fichier (1, 2…) ou texte de l'en-tête
      colonne_cible          ID de la colonne Grist (créée si absente)
      type                   Texte, Entier, Décimal ou Date (Texte par défaut)
      libelle                libellé de la colonne si Sqrrl la crée (facultatif)

Le profil ne contient aucune logique métier : contrôles et calculs se font dans Grist, en formules.
"""
import datetime as dt
import re
from dataclasses import dataclass, field

import pandas as pd

from grist import find_table, get_records, list_tables
from tableur import canon, clean_header, detect_header, match_key, read_raw

PROFILS_TABLE = "Sqrrl_Profils"
COLONNES_TABLE = "Sqrrl_Profils_Colonnes"

# Type déclaré (libellé français ou type Grist) → type Grist
TYPES = {
    "texte": "Text", "text": "Text", "": "Text",
    "entier": "Int", "int": "Int",
    "decimal": "Numeric", "nombre": "Numeric", "numeric": "Numeric",
    "date": "Date",
}


@dataclass
class ColonneProfil:
    source: str            # « 4 » (position) ou « Nom de famille » (en-tête)
    cible: str             # ID de colonne Grist
    type: str = "Text"     # type Grist
    libelle: str = ""

    @property
    def position(self) -> int | None:
        return int(self.source) if self.source.isdigit() else None


@dataclass
class Profil:
    nom: str
    table_cible: str
    champ_pj: str = ""
    entete: bool = False
    nb_colonnes: int | None = None
    colonnes: list[ColonneProfil] = field(default_factory=list)

    def resume(self) -> dict:
        """Ce que l'interface affiche du profil."""
        return {"nom": self.nom, "table": self.table_cible, "champ_pj": self.champ_pj,
                "colonnes": len(self.colonnes)}


def _get(fields: dict, *names):
    """Valeur d'une colonne, quel que soit l'ID donné par Grist à l'import (« Table_cible », « table_cible »…)."""
    keys = {canon(k): k for k in fields}
    for n in names:
        k = keys.get(canon(n))
        if k is not None:
            return fields[k]
    return None


def _text(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return clean_header(v)


def load_profiles(doc_id: str, api_key: str) -> tuple[dict[str, Profil], list[str]]:
    """
    Lit les profils du document Grist. Retourne ({nom: Profil}, [avertissements]).
    Pas de tables de profils : ({}, []).
    """
    tables = list_tables(doc_id, api_key)
    t_prof, t_cols = find_table(PROFILS_TABLE, tables), find_table(COLONNES_TABLE, tables)
    if not t_prof:
        return {}, []
    warnings = []
    profiles, by_row = {}, {}
    for rec in get_records(doc_id, t_prof, api_key):
        f = rec["fields"]
        nom, table = _text(_get(f, "nom")), _text(_get(f, "table_cible"))
        if not nom:
            continue
        if not table:
            warnings.append(f"Profil « {nom} » : table cible manquante")
            continue
        nb = _get(f, "nb_colonnes")
        try:
            nb = int(nb) if nb not in (None, "") else None
        except (TypeError, ValueError):
            nb = None
        entete = _get(f, "entete", "en_tete")
        profiles[nom] = Profil(nom=nom, table_cible=table, champ_pj=_text(_get(f, "champ_pj")),
                               entete=entete is True or _text(entete).lower() in ("oui", "true", "1", "x"),
                               nb_colonnes=nb)
        by_row[rec["id"]] = nom

    if t_cols:
        for rec in get_records(doc_id, t_cols, api_key):
            f = rec["fields"]
            ref = _get(f, "profil")
            nom = by_row.get(ref) if isinstance(ref, int) else _text(ref)
            source, cible = _text(_get(f, "source")), _text(_get(f, "colonne_cible"))
            if nom not in profiles or not source or not cible:
                continue
            type_ = TYPES.get(canon(_text(_get(f, "type"))))
            if type_ is None:
                warnings.append(f"Profil « {nom} », colonne {cible} : type « {_get(f, 'type')} » inconnu, "
                                "Texte utilisé")
                type_ = "Text"
            profiles[nom].colonnes.append(ColonneProfil(source=source, cible=cible, type=type_,
                                                        libelle=_text(_get(f, "libelle"))))
    for nom in [n for n, p in profiles.items() if not p.colonnes]:
        warnings.append(f"Profil « {nom} » : aucune colonne définie")
        del profiles[nom]
    return profiles, warnings


def suggest_profile(profiles: dict[str, Profil], label: str) -> str | None:
    """Profil proposé d'office pour un champ PJ (même libellé, à la casse et aux accents près)."""
    key = canon(label)
    return next((p.nom for p in profiles.values() if p.champ_pj and canon(p.champ_pj) == key), None)


# ── Conversion des valeurs ───────────────────────────────────────────────────

_DATE_RE = re.compile(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})$")


def _is_empty(v) -> bool:
    return v is None or (isinstance(v, float) and pd.isna(v)) or (isinstance(v, str) and not v.strip())


def _number(v):
    """Nombre depuis une cellule (« 1 234,5 », « 59388,570 », 12.0) ; None si ce n'en est pas un."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    s = re.sub(r"[\s  ]", "", str(v)).replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def convert(v, grist_type: str, compact: bool = False):
    """
    Valeur convertie au type déclaré. Une valeur non convertible est gardée telle quelle :
    Grist l'affiche en erreur dans la colonne, ce qui la rend visible.
    """
    if _is_empty(v):
        return None
    if grist_type == "Text":
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        if isinstance(v, (pd.Timestamp, dt.datetime, dt.date)):
            return pd.Timestamp(v).strftime("%d/%m/%Y")
        s = re.sub(r"[  ]+", " ", str(v)).strip()
        return re.sub(r"\s+", "", s) if compact else s
    if grist_type in ("Int", "Numeric"):
        n = _number(v)
        if n is None:
            return str(v).strip()
        if grist_type == "Int":
            return int(n) if float(n).is_integer() else n
        return float(n)
    if grist_type == "Date":
        if isinstance(v, (pd.Timestamp, dt.datetime, dt.date)):
            return pd.Timestamp(v).normalize()
        m = _DATE_RE.match(str(v).strip())
        if m:
            d, mo, y = (int(x) for x in m.groups())
            try:
                return pd.Timestamp(year=y + 2000 if y < 100 else y, month=mo, day=d)
            except ValueError:
                pass
        try:
            return pd.Timestamp(str(v).strip()).normalize()
        except ValueError:
            return str(v).strip()
    return v


# ── Application à un fichier ─────────────────────────────────────────────────

def _lines_list(nums: list[int], limit: int = 8) -> str:
    shown = ", ".join(str(n) for n in nums[:limit])
    return shown + (f"… (+{len(nums) - limit})" if len(nums) > limit else "")


def apply_profile(content: bytes, kind: str, profil: Profil, options: dict) -> tuple[pd.DataFrame, dict]:
    """
    Lit un fichier selon le profil. Retourne (DataFrame aux colonnes cibles, infos) ;
    infos = {"types": {colonne: type Grist}, "labels": {colonne: libellé}, "warnings": [...]}.
    Lève ValueError si une colonne du profil est introuvable dans le fichier.
    """
    raw = read_raw(content, kind)
    raw = raw.dropna(how="all")
    raw.columns = range(raw.shape[1])
    warnings = []

    # En-tête : seulement si le profil l'annonce (les lignes de titre au-dessus sont ignorées)
    headers = {}
    if profil.entete and not raw.empty:
        known = [c.source for c in profil.colonnes if c.position is None]
        h_row, start = detect_header(raw.reset_index(drop=True), known)
        if h_row is not None:
            headers = {canon(v): i for i, v in enumerate(raw.iloc[h_row]) if not _is_empty(v)}
        raw = raw.iloc[start:]

    # Colonne du fichier pour chaque colonne du profil
    idx = {}
    for c in profil.colonnes:
        if c.position is not None:
            if c.position > raw.shape[1]:
                raise ValueError(f"le profil « {profil.nom} » attend une colonne {c.position}, "
                                 f"le fichier n'en a que {raw.shape[1]}")
            idx[c.cible] = c.position - 1
        else:
            found = match_key(canon(c.source), headers)
            if found is None:
                raise ValueError(f"colonne « {c.source} » introuvable dans le fichier (profil « {profil.nom} »)")
            idx[c.cible] = headers[found]

    # Lignes à écarter : 1re colonne vide (option), nombre de colonnes différent de celui attendu
    if options.get("require_first_col", True) and not raw.empty:
        raw = raw[raw[0].map(lambda v: not _is_empty(v))]
    if profil.nb_colonnes and not raw.empty:
        widths = raw.apply(lambda r: (r.last_valid_index() or 0) + 1 if r.notna().any() else 0, axis=1)
        bad = widths[widths != profil.nb_colonnes]
        if len(bad):
            # n° de ligne dans le fichier (index d'origine, compté à partir de 1)
            nums = [int(i) + 1 for i in bad.index]
            warnings.append(f"{len(bad)} ligne{'s' if len(bad) > 1 else ''} écartée{'s' if len(bad) > 1 else ''} : "
                            f"{profil.nb_colonnes} colonnes attendues (ligne{'s' if len(bad) > 1 else ''} "
                            f"{_lines_list(nums)})")
            raw = raw.drop(bad.index)

    compact = bool(options.get("compact_text"))
    data = {c.cible: [convert(v, c.type, compact) for v in raw[idx[c.cible]]] for c in profil.colonnes}
    df = pd.DataFrame(data, dtype=object).reset_index(drop=True)
    infos = {
        "types": {c.cible: c.type for c in profil.colonnes},
        "labels": {c.cible: c.libelle or c.cible for c in profil.colonnes},
        "warnings": warnings,
    }
    return df, infos
