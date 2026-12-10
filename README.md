# Bot météo Polymarket en simulation

Le bot surveille les marchés de température maximale de Paris, Londres, Madrid, Tokyo, Séoul (Incheon), Singapour, Pékin, Amsterdam et Buenos Aires. Lorsqu'un candidat répond aux critères, il envoie un **topo dans Discord** avec trois boutons : **Simuler**, **Passer** et **Détails**, ainsi qu’un lien vers le marché. Seul un clic sur Simuler crée une position fictive. Les simulations en cours et les résultats sont affichés dans deux salons distincts, chacun avec un message actualisé. Une position ouverte affiche aussi le prix du contrat, sa valeur de revente estimée et un bouton de clôture fictive. Il ne se connecte à aucun compte Polymarket et ne place aucun ordre.

## Données et règle expérimentale

- Gamma : marché quotidien, règles et identifiant du contrat.
- Aviation Weather Center : station ICAO désignée dans les règles et relevés METAR.
- Open-Meteo Ensemble : scénarios horaires GFS et ECMWF.
- CLOB : prix vendeur et liquidité du contrat « No ».
- Polymarket Data API : résultat officiel et montants versés à chaque issue.

Le bot examine « No » quand le prix indicatif de « Yes » est entre 75 et 95 % et que le pic prévu est dans 1 à 12 heures. Il exige au moins 10 scénarios de chacun des deux ensembles météo, évalue aussi une incertitude élargie à 2,5 °C, et retient la plus prudente des probabilités « No ». Les modèles ne doivent pas différer de plus de 20 points, et cette estimation prudente doit dépasser le coût effectif de 15 points. Le carnet doit présenter un écart achat/vente d'au plus 0,08 $ et assez d'acheteurs pour revendre toutes les parts simulées. Ces seuils sont des filtres de recherche, sans garantie statistique.

Le coût parcourt les offres du carnet pour couvrir la mise entière **frais inclus**. Les frais météo de 5 % sont simulés en dollars sur les transactions du protocole actuel. La mise simulée reste fixe : **2 $**. Au clic, les données sont revérifiées ; si le signal a disparu, rien n'est enregistré. Le bot limite les alertes et les acceptations à **une par capitale et par date**, et **trois par date** au total. Il conserve ainsi au maximum trois propositions quotidiennes, même si vous en passez une.

Ces seuils sont des hypothèses à mesurer, pas une promesse de rentabilité. Le modèle météo n’est pas encore calibré sur les erreurs historiques de chaque station. Les METAR spéciaux (SPECI) sont exclus et le groupe T en dixièmes de degré est prioritaire selon les règles de résolution. Le résultat simulé utilise le carnet revérifié au clic ; une vraie exécution pourrait différer.

## Installer et lancer

Python 3.10+ et `discord.py` 2.4+ :

```bash
python3 -m pip install -r requirements.txt
```

Créer une application avec un bot dans le [portail Discord](https://discord.com/developers/applications). Par défaut, le bot envoie les alertes en message privé au propriétaire de l'application Discord. Définir `DISCORD_CHANNEL_ID` pour les propositions, `DISCORD_POSITIONS_CHANNEL_ID` pour les simulations en cours, `DISCORD_BILAN_CHANNEL_ID` pour les résultats, `DISCORD_STATUS_CHANNEL_ID` pour le statut et `DISCORD_OWNER_USER_ID` pour réserver les décisions au propriétaire. Accorder l'accès au bot dans chaque salon privé. Positions, bilan et statut gardent chacun un seul message actualisé ; si le dernier contrôle du statut date de plus de 45 minutes, le bot peut être arrêté. Les boutons Discord ne nécessitent pas l'accès privilégié au contenu des messages.

Définir les trois variables d'environnement dans votre terminal ou gestionnaire de secrets, sans placer le jeton dans le code :

```bash
export DISCORD_BOT_TOKEN='...'
python3 discord_app.py
```

Le processus doit rester lancé pour surveiller les marchés. Il scanne au démarrage puis toutes les 30 minutes. Seul le propriétaire de l'application Discord, ou le compte indiqué par `DISCORD_OWNER_USER_ID`, peut choisir. Les boutons en attente continuent à fonctionner après un redémarrage si `DATA_DIR` pointe vers un volume persistant. L'ancien nom de variable `DISCORD_TOKEN` est aussi accepté pour faciliter le remplacement d'un bot existant. Au démarrage, les anciennes commandes Discord globales du bot de trading sont retirées. Pour essayer le scanner sans Discord :

```bash
python3 weather_scan.py --cities paris london
```

`data/scans.jsonl` conserve les observations, `data/pending_alerts.json` les alertes et leurs choix, `data/paper_positions.json` les positions fictives. Ces fichiers restent locaux et sont exclus de Git. Les quatre salons sont regroupés dans la catégorie privée « 🌤️ MÉTÉO · SIMULATION » : statut, propositions, positions et bilan. Le salon positions affiche les simulations en cours, leur mise, leur prix d’entrée, le pourcentage OUI indicatif et le montant récupérable si la position était vendue sur les offres d'achat du carnet. Ces prix sont actualisés environ toutes les deux minutes. Le bouton **Clore** apparaît seulement si une vente fictive complète est possible ; il donne une prévisualisation privée, puis demande une confirmation. Le carnet et la résolution sont revérifiés avant d'inscrire la vente fictive. Si la somme récupérable baisse de plus de 5 % depuis la prévisualisation, la position reste ouverte. Le salon bilan affiche les ventes fictives, les résolutions officielles, le gain ou la perte fictifs et une mesure de l'erreur des prévisions. Les commandes privées **/positions** et **/bilan** restent disponibles. Le bot attend un résultat binaire officiel pour régler une position non clôturée ; un marché en litige ou annulé reste en attente.

## Vérification

```bash
python3 -m unittest discover -s tests -v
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
