# Equity Intelligence V10 — installation Render

## Fichiers
- `index.html` : interface V9 conservée + onglet 15 « Valorisation historique ».
- `equity_backend_sec.py` : backend SEC + historique Twelve Data et calcul des multiples quotidiens.
- `requirements.txt` : dépendances Python.
- `render.yaml` : configuration Render.

## Variables Render à conserver
- `SEC_USER_AGENT` : ton User-Agent SEC existant.
- `TWELVEDATA_API_KEY` : ta clé Twelve Data existante (ne jamais la mettre dans GitHub ou dans le HTML).

Aucun changement d'abonnement ou de clé Twelve Data n'est requis pour essayer la V10. L'endpoint utilise `time_series` en `1day`, avec au plus 5 000 observations par symbole. L'application ne demande les données que si son cache a plus de 20 heures, ou si tu cliques sur « Actualiser l'historique ».

## Déploiement
1. Fais une copie de sauvegarde du dépôt V9.
2. Remplace `index.html`, `equity_backend_sec.py`, `requirements.txt` et `render.yaml` par les fichiers du ZIP.
3. Vérifie les variables d'environnement Render existantes. Ne colle pas la clé API dans le dépôt.
4. Commit/push sur GitHub puis laisse Render redéployer.
5. Ouvre `/health` : `version` doit indiquer `1.0` et `twelve_data_configured` doit être `true`.
6. Charge NVDA puis ouvre « 15 · Valorisation historique ».

## Consommation API
- Premier chargement historique par ticker : un appel `time_series` Twelve Data (1 crédit standard par symbole, sous réserve des règles du forfait).
- Le backend existant appelle aussi `/quote` pour le cours courant lors de l’analyse SEC : compter donc jusqu’à 2 appels standards par ticker lors d’un premier chargement (quote + historique).
- Pour 23 tickers chargés une fois : environ 46 appels standards, puis les changements de ratio et de période ne font aucun appel API.
- Le bouton d’actualisation historique force un nouvel appel `time_series`; une nouvelle analyse SEC peut aussi appeler `/quote`.
- Cache serveur de 20 h par ticker. Le bouton d'actualisation force un appel.
- `api_calls_local` compte les appels enregistrés dans le fichier de cache local ; ce n'est pas le compteur officiel Twelve Data.

## Persistance Render
Le cache utilise `EQUITY_DATA_DIR` si défini, sinon `/tmp/equity_intelligence_cache`. Le système de fichiers du plan gratuit Render est éphémère : le cache peut disparaître lors d'un redémarrage ou redéploiement, et les historiques seront alors retéléchargés. Pour le conserver durablement, il faut un disque persistant Render (offre payante) monté par exemple sur `/var/data`, puis définir `EQUITY_DATA_DIR=/var/data/equity_cache`.

## Méthodes et limites financières
- P/FCF = capitalisation / FCF LTM.
- P/OCF = capitalisation / OCF LTM.
- P/E = capitalisation / résultat net LTM.
- EV/EBIT = (capitalisation + dette courante + dette non courante − trésorerie) / EBIT LTM.
- Les fondamentaux sont filtrés selon leur date de dépôt SEC (`filed`) pour éviter d'utiliser un résultat avant sa publication.
- Les ratios sont laissés vides si les quatre trimestres, les actions en circulation ou les données de bilan ne sont pas disponibles. Si les actions ordinaires ne sont pas disponibles, les actions diluées moyennes peuvent servir de proxy et sont signalées.
- P/NTM et PEG sont indicatifs et calculés à partir de la première prévision EPS future disponible dans le classeur CTO. Ils ne constituent pas une archive quotidienne de consensus.
- Le graphe quotidien est limité à l'historique de prix renvoyé par Twelve Data (maximum 5 000 points par appel).

## Validation effectuée
Syntaxe Python et JavaScript contrôlée localement. Les appels live SEC/Twelve Data et le déploiement Render doivent être validés depuis ton instance, car ils nécessitent tes variables d'environnement et ton accès API.
