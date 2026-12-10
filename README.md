# Sqrrl

Import des pièces jointes tableur (.xlsx, .xls, .ods, .csv, .txt tabulé) d'une démarche **Démarches Numériques** vers des tables **Grist** : une table par champ PJ, une ligne par ligne de fichier, avec `dossier_number` et `source_filename`.

## Fonctionnement

1. Saisie des tokens DN et Grist, du n° de démarche et de l'ID du document Grist.
2. Filtres : statuts (un ou plusieurs) et groupes instructeurs.
   Le token DN et le numéro de démarche sont vérifiés à la saisie (titre affiché), de même que le token et l'ID Grist (nom du document affiché).
   Si DN répond 403, le token est restreint à des adresses IP : Sqrrl affiche l'IP publique à autoriser dans le profil DN.
3. Analyse : tous les champs PJ du schéma de la démarche (y compris blocs répétables), avec un aperçu pris dans les 100 dossiers les plus récents. Un champ ajouté tardivement à la démarche est donc bien proposé.
4. Import en flux (SSE) de tous les dossiers filtrés. Pour chaque champ :
   - la table est créée si besoin, les colonnes nouvelles sont ajoutées au fil de l'eau ;
   - doublons (même `dossier_number`) : **Ignorer**, **Remplacer** (nouvelles lignes insérées avant suppression des anciennes) ou **Ajouter quand même**.
   - PJ téléchargées en parallèle (2 à la fois par défaut, variable `DOWNLOAD_WORKERS`, 16 dossiers d'avance ;
     jusqu'à 3 essais par fichier ; si les connexions simultanées sont coupées, la suite passe en un par un), doublons repérés au départ via l'API SQL de Grist (2 colonnes lues, par pages)
     (les dossiers ignorés ne sont pas téléchargés), lignes écrites dans Grist par lots (≤ 500 lignes ou toutes les 3 s) ;
     si un lot est refusé, ses dossiers sont réécrits un à un pour isoler celui en erreur.

### Tableurs mal formatés

Seule la première feuille est lue. Sont gérés automatiquement :
- en-têtes écrits différemment d'un fichier à l'autre (retours à la ligne, espaces, ponctuation) : rapprochés dans la même colonne Grist ;
- blocs de colonnes recopiés côte à côte au lieu d'ajouter des lignes : empilés ;
- lignes de titre au-dessus du tableau ignorées, ligne d'en-tête repérée automatiquement ;
- fichiers sans en-tête : colonnes nommées d'après le fichier montré en aperçu (même ordre) ;
- colonnes et lignes vides, nombres entiers lus comme décimaux ;
- fichiers texte tabulés (.txt, .tsv) et virgule décimale (« 59388,570 ») ;
- colonne créée numérique qui reçoit ensuite du texte (« 2A », « 01 ») : passée en Texte dans Grist.

Options : ignorer les lignes sans valeur en 1re colonne (totaux, notes), supprimer les espaces dans les valeurs texte (identifiants type « AB 12 34 56 »).

### Profils d'import (fichiers à format fixe)

Pour un fichier dont le format est connu d'avance (ex. fichiers d'import de l'enquête SLS), un **profil** indique
quelle colonne du fichier va dans quelle colonne Grist, avec quel type. Les profils ne sont pas dans le code :
Sqrrl les lit dans deux tables du document Grist cible. Sans ces tables, rien ne change.

| `Sqrrl_Profils` (une ligne par profil) | |
|---|---|
| `nom` | nom affiché (« SLS 2027 ») |
| `champ_pj` | libellé du champ PJ DN : le profil y est présélectionné (facultatif) |
| `table_cible` | table Grist où écrire, existante (ex. table OTP) ou créée |
| `entete` | `oui` si le fichier a une ligne d'en-tête, sinon colonnes repérées par position |
| `nb_colonnes` | nombre de colonnes attendu : les lignes différentes sont écartées et signalées (facultatif) |

| `Sqrrl_Profils_Colonnes` (une ligne par colonne) | |
|---|---|
| `profil` | nom du profil (ou référence vers `Sqrrl_Profils`) |
| `source` | position dans le fichier (`1`, `2`…) ou texte de l'en-tête |
| `colonne_cible` | ID de la colonne Grist (créée si absente) |
| `type` | `Texte`, `Entier`, `Décimal` ou `Date` (Texte par défaut) |
| `libelle` | libellé si Sqrrl crée la colonne (facultatif) |

Le plus simple est d'importer deux CSV nommés `Sqrrl_Profils.csv` et `Sqrrl_Profils_Colonnes.csv` dans le document.
À l'étape 03, chaque champ PJ propose la liste des profils. Le profil ne contient aucune logique métier :
contrôles et calculs se font dans Grist, en colonnes formules.

Écrire dans une table partagée (ex. table OTP) est sans risque pour ses propres lignes :
- seules les lignes écrites par Sqrrl (`source_filename` rempli) comptent comme doublons, et seules elles
  peuvent être remplacées ;
- avec un profil, Sqrrl ne change jamais le type d'une colonne existante ;
- aucune valeur n'est envoyée aux colonnes formules.

## Vue « Export .txt » pour Grist

`/export` est une vue personnalisée Grist qui transforme une colonne de texte en fichier : une valeur par ligne,
sans en-tête ni guillemets, en UTF-8, dans l'ordre et avec les filtres de la vue (ex. lignes au format d'import
SLS calculées par formule). Dans Grist : « Ajouter une vue » → « Personnalisée » → URL `https://<sqrrl>/export`,
accès « lecture de la table », puis choisir la colonne à exporter dans le panneau de la vue. Nom du fichier et fin
de ligne (CRLF/LF) sont mémorisés dans la vue.

## Installation

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python app.py
```

Puis http://localhost:5000.

`static/dsfr/` contient une version allégée du [DSFR](https://github.com/GouvernementFR/dsfr) : CSS principal, polices Marianne (woff2), icônes système et icônes utilisées par les composants. Pas de JS DSFR (aucun composant interactif).

## Sécurité

Les tokens ne sont jamais stockés : ils sont envoyés en POST et conservés en mémoire le temps de démarrer l'import (5 min max). Ne pas lancer en production avec `FLASK_DEBUG=1`.
