# Bot météo Polymarket en simulation

Le bot surveille les marchés de température maximale de Paris, Londres, Madrid, Tokyo, Séoul (Incheon), Singapour, Pékin, Amsterdam et Buenos Aires. Dès qu'un candidat satisfait les critères, il crée **automatiquement une position fictive** et publie le topo dans Discord. Les simulations en cours et les résultats sont affichés dans deux salons distincts, chacun avec un message actualisé. Une position ouverte affiche aussi le prix du contrat, sa valeur de revente estimée et un bouton de clôture fictive. Il ne se connecte à aucun compte Polymarket et ne place aucun ordre.

Deux autres scanners NBA fonctionnent dans le même processus, avec des salons et fichiers de suivi séparés : **seuils de total de points** et **comparaison des cotes avant match**. Ils créent eux aussi automatiquement leurs positions fictives. Le scanner de cotes exige une clé `ODDS_API_KEY` ; tant qu'elle manque, son statut le dit et il ne publie aucun signal. Une erreur de l'API de cotes met le statut en rouge et empêche de nouvelles simulations pendant ce scan.

## Données et règle expérimentale

- Gamma : marché quotidien, règles et identifiant du contrat.
- Aviation Weather Center : station ICAO désignée dans les règles et relevés METAR.
- Open-Meteo Ensemble : scénarios horaires GFS et ECMWF.
- CLOB : prix vendeur et liquidité du contrat « No ».
- Polymarket Data API : résultat officiel et montants versés à chaque issue.

Le bot examine « No » quand le prix indicatif de « Yes » est entre 75 et 95 % et que le pic prévu est dans 1 à 12 heures. Il exige au moins 10 scénarios de chacun des deux ensembles météo, évalue aussi une incertitude élargie à 2,5 °C, et retient la plus prudente des probabilités « No ». Les modèles ne doivent pas différer de plus de 20 points, et cette estimation prudente doit dépasser le coût effectif de 15 points. Le carnet doit présenter un écart achat/vente d'au plus 0,08 $ et assez d'acheteurs pour revendre toutes les parts simulées. Ces seuils sont des filtres de recherche, sans garantie statistique.

Le coût parcourt les offres du carnet pour couvrir la mise entière **frais inclus**. Les frais météo de 5 % sont simulés en dollars sur les transactions du protocole actuel. La mise simulée reste fixe : **2 $**. Le bot limite les positions à **une par capitale et par date**, et **trois par date** au total. Les anciennes propositions à bouton encore en attente sont expirées au prochain scan.

## Deux stratégies NBA

**Seuils** : dans un même match, acheter fictivement `Over` sur une ligne basse et `Under` sur une ligne haute couvre tous les scores. Le bot exige des marchés « full.total » avec règles de résolution compatibles, au moins cinq parts par contrat, les deux carnets disponibles et un paiement minimal supérieur au coût simulé d'au moins 0,10 $. La mise totale est plafonnée à 10 $. Le calcul utilise les frais des marchés. Cela ne garantit pas une exécution réelle simultanée : entre deux achats, les offres peuvent changer ou disparaître.

**Cotes NBA** : pour le vainqueur d'un match à venir, le bot compare le prix achetable sur Polymarket, frais compris, à la médiane des probabilités de trois bookmakers au moins. Il retire la marge de chaque bookmaker avant la comparaison. Il exige des cotes de moins de dix minutes, un désaccord entre bookmakers limité à 12 points, un écart estimé d'au moins sept points, un carnet revendable et une mise fictive d'au plus 6 $. Les paris simulés restent risqués ; le consensus n'est pas une probabilité garantie ou calibrée.

Le scan des seuils tourne toutes les 30 minutes. Celui des cotes tourne toutes les deux heures pour rester dans le quota gratuit de The Odds API (une région et le marché `h2h`). Les positions et bilans sont rafraîchis environ toutes les deux minutes. Les deux stratégies acceptent une seule simulation par match et par stratégie. La résolution repose sur le résultat officiel Polymarket, y compris les paiements à 50/50 en cas de match annulé. La vente fictive est proposée uniquement si tous les contrats peuvent être vendus au carnet ; le montant est revérifié à la confirmation.

Ces seuils sont des hypothèses à mesurer, pas une promesse de rentabilité. Le modèle météo n’est pas encore calibré sur les erreurs historiques de chaque station. Les METAR spéciaux (SPECI) sont exclus et le groupe T en dixièmes de degré est prioritaire selon les règles de résolution. Le résultat simulé utilise le carnet revérifié au clic ; une vraie exécution pourrait différer.

## Installer et lancer

Python 3.10+ et `discord.py` 2.4+ :

```bash
python3 -m pip install -r requirements.txt
```

Créer une application avec un bot dans le [portail Discord](https://discord.com/developers/applications). Par défaut, le bot envoie les alertes météo en message privé au propriétaire de l'application Discord. Définir `DISCORD_CHANNEL_ID` pour les alertes météo, `DISCORD_POSITIONS_CHANNEL_ID` pour les simulations en cours, `DISCORD_BILAN_CHANNEL_ID` pour les résultats, `DISCORD_STATUS_CHANNEL_ID` pour le statut et `DISCORD_OWNER_USER_ID` pour réserver les clôtures au propriétaire. Accorder l'accès au bot dans chaque salon privé. Positions, bilan et statut gardent chacun un seul message actualisé ; si le dernier contrôle du statut date de plus de 45 minutes, le bot peut être arrêté. Les boutons Discord ne nécessitent pas l'accès privilégié au contenu des messages.

Pour les nouveaux groupes, définir `THRESHOLDS_ALERTS_CHANNEL_ID`, `THRESHOLDS_POSITIONS_CHANNEL_ID`, `THRESHOLDS_BILAN_CHANNEL_ID`, `THRESHOLDS_STATUS_CHANNEL_ID`, puis les quatre équivalents `NBA_ODDS_...`. Sans identifiant d'alerte, la stratégie correspondante reste inactive. `ODDS_API_KEY` est le secret The Odds API, à stocker dans Railway et jamais dans le dépôt. La clé gratuite est disponible sur [The Odds API](https://the-odds-api.com/sports/nba-odds.html).

Définir les trois variables d'environnement dans votre terminal ou gestionnaire de secrets, sans placer le jeton dans le code :

```bash
export DISCORD_BOT_TOKEN='...'
python3 discord_app.py
```

Le processus doit rester lancé pour surveiller les marchés. La météo scanne au démarrage puis toutes les 30 minutes. Seul le propriétaire de l'application Discord, ou le compte indiqué par `DISCORD_OWNER_USER_ID`, peut clore une position fictive. Les boutons de clôture continuent à fonctionner après un redémarrage si `DATA_DIR` pointe vers un volume persistant. L'ancien nom de variable `DISCORD_TOKEN` est aussi accepté pour faciliter le remplacement d'un bot existant. Au démarrage, les anciennes commandes Discord globales du bot de trading sont retirées. Pour essayer les scanners sans Discord :

```bash
python3 weather_scan.py --cities paris london
python3 strategy_scan.py
```

`data/scans.jsonl` conserve les observations, `data/pending_alerts.json` les alertes et leurs choix, `data/paper_positions.json` les positions fictives. Ces fichiers restent locaux et sont exclus de Git. Les quatre salons sont regroupés dans la catégorie privée « 🌤️ MÉTÉO · SIMULATION » : statut, propositions, positions et bilan. Le salon positions affiche les simulations en cours, leur mise, leur prix d’entrée, le pourcentage OUI indicatif et le montant récupérable si la position était vendue sur les offres d'achat du carnet. Ces prix sont actualisés environ toutes les deux minutes. Le bouton **Clore** apparaît seulement si une vente fictive complète est possible ; il donne une prévisualisation privée, puis demande une confirmation. Le carnet et la résolution sont revérifiés avant d'inscrire la vente fictive. Si la somme récupérable baisse de plus de 5 % depuis la prévisualisation, la position reste ouverte. Le salon bilan affiche les ventes fictives, les résolutions officielles, le gain ou la perte fictifs et une mesure de l'erreur des prévisions. Les commandes privées **/positions** et **/bilan** restent disponibles. Le bot attend un résultat binaire officiel pour régler une position non clôturée ; un marché en litige ou annulé reste en attente.

Les nouvelles stratégies stockent leurs positions dans `data/thresholds_positions.json` et `data/nba_odds_positions.json`. Chacune a ses propres messages de statut, positions et bilan. Les trois catégories privées du serveur Discord possèdent aussi un salon de guide : `#strategie-meteo`, `#strategie-seuils` et `#strategie-cotes-nba`. La météo conserve ses commandes privées **/positions** et **/bilan**. Les nouveaux salons offrent leurs tableaux directement. Aucun bouton d'achat réel n'est présent.

## Vérification

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest test_strategy_scan.py -v
```

Le fonctionnement en direct exige un accès HTTPS valide aux API et un jeton Discord personnel. Le programme conserve la vérification TLS. En France, Polymarket indique que l'ouverture de positions est interdite ; ce projet reste donc strictement en lecture et en simulation.

## Sources

- [Événements Gamma](https://docs.polymarket.com/api-reference/events/get-event-by-slug)
- [Carnet d'ordres CLOB](https://docs.polymarket.com/api-reference/market-data/get-order-book)
- [Frais de trading météo](https://help.polymarket.com/en/articles/13364478-trading-fees)
- [Résolution officielle](https://docs.polymarket.com/api-reference/markets/get-resolution-state)
- [Open-Meteo Ensemble](https://open-meteo.com/en/docs/ensemble-api)
- [Aviation Weather Center](https://aviationweather.gov/data/api/)
- [Restrictions géographiques Polymarket](https://docs.polymarket.com/api-reference/geoblock)
- [The Odds API, NBA](https://the-odds-api.com/sports/nba-odds.html)
