# Equity Intelligence V9 — Financial & Forecast Tracker

## Contenu
- `index.html` : interface responsive du dashboard.
- `equity_backend_sec.py` : API SEC/XBRL + Twelve Data + import du classeur de prévisions Excel.
- `requirements.txt` : dépendances.
- `render.yaml` : configuration Render.

## Déploiement Render
1. Remplacer les fichiers de ton dépôt GitHub par ceux de cette archive.
2. Commit / Push : Render redéploie automatiquement.
3. Dans Render > Environment, conserver `SEC_USER_AGENT` et `TWELVEDATA_API_KEY`.
4. Attendre l'état **Live** puis ouvrir le dashboard.

Variables d'environnement :
- `SEC_USER_AGENT` : User-Agent avec un contact email valide.
- `TWELVEDATA_API_KEY` : clé Twelve Data (facultative pour l'analyse SEC, nécessaire pour le cours de marché).

## Import du fichier CTO Suivi Stock.xlsx
1. Ouvrir l'onglet **13 · Prévisions CTO**.
2. Sélectionner le classeur `.xlsx` puis cliquer **Importer / actualiser le classeur**.
3. Choisir un ticker dans la liste pour consulter ses prévisions.
4. Le classeur fourni contient 23 onglets société reconnus : TSM, GOOGL, AMZN, META, NVDA, MSFT, SPGI, ATEYY, CRM, MSCI, MA, COHR, AVGO, LITE, AMD, FTNT, BKNG, FISV, SOFI, HIMS, ELF, KNSL et BTG. Les onglets auxiliaires de calcul/synthèse sont ignorés.

### Structure actuellement reconnue
Chaque onglet société doit comporter :
- le ticker GoogleFinance dans la formule de `C5` ;
- `Years` en `B11` et les années de prévision de `C11` à `I11` ;
- CA en ligne 12, croissance CA en ligne 13 ;
- EBIT / EBITDA en ligne 15, marge correspondante en ligne 14 ;
- marge nette en ligne 18, marge FCF en ligne 19 ;
- EPS en ligne 20, P/E bas en ligne 21, P/E haut en ligne 22 ;
- cash-flow par action en ligne 23.

Les cellules numériques et les chaînes comme `2,61 B`, `666 M` sont reconnues. Les montants sont ramenés en milliards pour l'affichage des séries financières. Les cellules de marge saisies comme `25` en format général sont interprétées comme 25 % ; les valeurs décimales comme `0,25` restent 25 %.

### Séparation des données
- **SEC/XBRL** : résultats réellement publiés.
- **Classeur utilisateur** : prévisions et hypothèses de valorisation.
- **Calculs dérivés** : croissance, cours implicite (EPS × P/E bas/haut), P/E au cours actuel et PEG indicatif.
- Le P/E au cours actuel et le PEG ne sont calculés que si le cours Twelve Data est disponible pour le ticker actuellement chargé dans l'analyse SEC.
- Le PEG indicatif utilise le cours actuel / EPS prévisionnel / croissance EPS en pourcentage. Il est laissé vide si la croissance EPS est nulle ou négative.
- Les objectifs et P/E bas/haut restent les hypothèses saisies dans le classeur ; ils ne sont pas présentés comme des consensus.

## Confidentialité et persistance
Le fichier Excel est envoyé au backend uniquement pour être lu et normalisé. Le backend ne le conserve pas. Le navigateur stocke ensuite les données normalisées dans son `localStorage`.
- Les données importées restent disponibles dans le même navigateur et le même profil.
- Pour les retrouver sur un autre appareil/navigateur, il faut réimporter le classeur.
- Un redéploiement Render ne supprime pas le classeur déjà stocké dans le navigateur.
- Pour une synchronisation PC/mobile automatique, il faudra une connexion Google Sheets privée (OAuth ou compte de service) dans une évolution ultérieure.

## KPI et backlog
- La page **KPI 5 ans & Backlog** permet de basculer entre séries annuelles (jusqu'à 10 exercices) et trimestrielles (jusqu'à 20 périodes).
- Elle trace la croissance du CA, la marge nette, la marge OCF et la marge FCF, en utilisant les périodes fiscales SEC.
- Le bloc backlog ne présente que les RPO disponibles dans les concepts XBRL standard (`RevenueRemainingPerformanceObligation` et, si publié, la part attendue sous 12 mois). Une entreprise peut publier un backlog uniquement dans ses commentaires ou via un tag XBRL propriétaire : il n'est alors pas inventé ni assimilé à un RPO standard.
- Les multiples de valorisation affichés dans Ratios sont un instantané au cours actuel (P/E TTM, P/FCF, P/OCF, EV/EBITDA si les données nécessaires existent). Le PEG prévisionnel peut être calculé avec le prochain EPS et sa croissance dans le classeur importé. Ce n'est pas une série historique des multiples.

## Limites à connaître
- Les onglets auxiliaires de synthèse ne sont pas importés comme une base de données : seules les feuilles société structurées sont reconnues.
- Les formules GoogleFinance et les formules Excel ne sont pas exécutées par le backend. Les principales valeurs de prévision sont lues ; les croissances et prix implicites sont recalculés à partir des hypothèses disponibles.
- Les multiples historiques P/E, P/FCF, P/OCF, EV/EBITDA et PEG ne sont pas inventés à partir de projections : ils nécessitent des cours et fondamentaux historiques datés. Cette V9 intègre les hypothèses P/E bas/haut de ton classeur et les valorisations prospectives par action.
- Les montants non suffixés sont interprétés selon les libellés de lignes et les ordres de grandeur du classeur. Vérifier les unités des onglets dont la devise ou l'échelle est différente.

## Lancement local
```bash
pip install -r requirements.txt
export SEC_USER_AGENT="Equity Intelligence (contact@email.com)"
export TWELVEDATA_API_KEY="ta_cle"
uvicorn equity_backend_sec:app --reload --port 8000
```
Puis ouvrir `http://127.0.0.1:8000`.
