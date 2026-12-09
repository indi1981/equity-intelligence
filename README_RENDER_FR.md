# Equity Intelligence V8 — Financial & Valuation Tracker

## Fichiers
- `index.html` : interface responsive avec vue annuelle/trimestrielle, historique KPI, backlog/RPO et onglet prévisions Google Sheets.
- `equity_backend_sec.py` : FastAPI, SEC/XBRL, Twelve Data et lecture Google Sheets en lecture seule.
- `requirements.txt` : dépendances Python.
- `render.yaml` : configuration Render.

## Variables Render existantes
- `SEC_USER_AGENT` : `Equity Intelligence (ton-email@example.com)`
- `TWELVEDATA_API_KEY` : clé Twelve Data (serveur uniquement).

## Connexion Google Sheets privée (lecture seule)
1. Dans Google Cloud Console, crée/sélectionne un projet et active **Google Sheets API**.
2. Crée un compte de service et génère une clé JSON.
3. Partage ton Google Sheet avec l'adresse e-mail du compte de service en rôle **Lecteur**.
4. Dans Render → Environment, ajoute :
   - `GOOGLE_SHEET_ID` : identifiant entre `/d/` et `/edit` dans l'URL Google Sheets.
   - `GOOGLE_SHEET_RANGE` : par exemple `Prévisions!A:Z` (nom exact de l'onglet).
   - `GOOGLE_SERVICE_ACCOUNT_JSON` : contenu JSON complet de la clé de compte de service, stocké comme variable secrète Render.
5. Redéploie. Le dashboard appelle `/api/forecasts?symbol=NVDA` après le chargement d'un ticker et filtre les lignes sur la colonne `Ticker` ou `Symbol`.

**Sécurité :** ne mets jamais la clé JSON dans GitHub, dans `index.html`, ni dans le Google Sheet. Le backend demande uniquement le scope `spreadsheets.readonly`.

### Structure conseillée du Google Sheet
Une ligne par ticker et exercice/année estimée, avec des en-têtes simples :

| Ticker | Année | CA estimé | EPS estimé | EBITDA estimé | PE estimé | Croissance EPS |
|---|---:|---:|---:|---:|---:|---:|
| NVDA | 2027 | ... | ... | ... | ... | ... |

Tu peux conserver tes intitulés actuels : le dashboard affiche les colonnes telles quelles. Pour automatiser les calculs et les graphiques, il faudra ensuite mapper les vrais intitulés de colonnes et la structure exacte de ton fichier.

## Données annuelles et trimestrielles
- Boutons Annuel / Trimestriel dans Historique KPI.
- CA, croissance YoY, marges nette/OCF/FCF, EBITDA, OCF et FCF.
- Les données SEC sont conservées avec période, tag XBRL et provenance.
- FCF = CFO − |Capex|.

## Backlog / RPO
Le backend repère les tags companyfacts dont le nom contient `RemainingPerformanceObligation`, `Backlog` ou `RemainingPerformance`. L'API Companyfacts ne restitue pas nécessairement les faits dimensionnés ni les extensions XBRL spécifiques de l'émetteur : une absence de résultat ne signifie donc pas que la société n'a pas de backlog. Il faut alors analyser le tableau/la note du filing.

## Multiples historiques
Les graphiques P/E, P/FCF, P/OCF, EV/EBITDA et PEG sont réservés aux séries réellement observées/calculables à chaque date. Ne pas reconstruire une série historique avec le seul cours actuel et les derniers comptes. La colonne PE estimé du Google Sheet pourra alimenter la série forward après validation de la structure du classeur. PEG exige un taux de croissance EPS prévisionnel daté et documenté.
