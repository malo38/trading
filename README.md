# Alertes météo Polymarket

Bot Discord de lecture seule côté Polymarket : il envoie deux types d'alertes dans `alertes-cotes`. **RELEVÉ** signale un `NON` sur une case déjà dépassée ou un `OUI` sur « X °C ou plus » dès que le maximum METAR arrondi atteint X. **PRÉVISION** signale un `OUI` ou `NON` lorsque le maximum prévu par Open-Meteo diffère nettement d'une cote encore achetable. Une prévision reste incertaine et ne prouve pas qu'un pari est rentable. Le bot ne passe aucun ordre et ne crée aucune simulation.

## Fonctionnement

- Villes : Tokyo (RJTT), Séoul (RKSI), Shanghai (ZSPD), Paris (LFPB), Londres (EGLC), Madrid (LEMD).
- Scan des six villes toutes les 2 minutes, toute la journée. Les prévisions sont mises en cache dix minutes.
- Lit les règles et la source de résolution de l'événement Polymarket, puis les METAR ordinaires de la station désignée. Exclut les SPECI, utilise la température en dixièmes dans la remarque `T` quand elle existe et applique l'arrondi du marché.
- Pour chaque station, la prévision utilise les trajectoires horaires ICON Ensemble d’[Open-Meteo](https://open-meteo.com/en/docs/ensemble-api). Pour chaque membre complet, le bot combine le maximum METAR connu avec les températures restantes (demi-heures interpolées jusqu’à 23 h 30 locales), puis applique l’arrondi du marché. La fréquence des scénarios gagnants estime la chance du côté OUI ou NON. Cette fréquence brute n’est pas calibrée sur les résultats historiques. Au moins 20 membres complets et des relevés espacés de 90 minutes au maximum depuis minuit sont nécessaires. Les alertes RELEVÉ gardent leur sens même en cas de panne du modèle ; leur probabilité est conditionnelle au maintien du relevé officiel.
- Le prix limite est le plus grand pas autorisé du carnet tel que le prix plus les frais d’achat par part et une marge restent inférieurs ou égaux à la probabilité estimée. Le bot lit le barème de chaque marché ([formule des frais](https://docs.polymarket.com/trading/fees)). La marge choisie est de 5 ¢ pour une prévision, 1 ¢ pour un seuil observé. Ces valeurs sont des réglages de prudence. Le calcul suppose une conservation jusqu’au règlement. Pour publier une alerte, tous les niveaux nécessaires aux 5 USDC de parts doivent être dans la limite. Le classement utilise l’écart estimé par part après frais.
- Vérifie que le marché accepte encore les ordres et que le carnet contient assez de parts pour un achat complet de 5 USDC. Le gain affiché n'existe que si la position gagne et si le prix reste disponible.
- Envoie au plus une alerte **RELEVÉ** par côté (OUI et NON) et deux alertes **PRÉVISION** par ville et par date. Pour une même ville et une même journée, tous les paris issus du même maximum prévu (température la plus fréquente des scénarios) se partagent une seule alerte. Le premier scan éligible retient la case au meilleur écart estimé après frais, avec priorité au OUI en cas d’égalité. Un nouveau maximum officiel peut donner une alerte RELEVÉ distincte. Un ancien message sans pic archivé compte déjà comme signal pour sa ville, sa date et son type. L'historique des alertes est conservé dans `DATA_DIR/weather_alerts.json`.

Le relevé ou le carnet peuvent être corrigés ou changer après une alerte. L'utilisateur vérifie la source et le prix au moment de sa décision.

## Discord

- `alertes-cotes` : alerte avec relevé, pourcentage de la case, meilleurs prix d'achat OUI et NON, et lien du marché.
- Sous chaque alerte, **Oui, je l'ai prise** ouvre un formulaire pour saisir le montant réellement investi en USDC et le prix moyen réellement payé en centimes. **Non, je passe** mémorise que l'alerte est ignorée. Les boutons restent utilisables après redémarrage du bot ; ils sont aussi ajoutés aux alertes récentes déjà publiées.
- **Chances et prix max** recalcule en privé l’estimation actuelle et vérifie le carnet, y compris sur une alerte antérieure à cette version.
- **Bilan** affiche en privé le prix moyen à l’alerte pour 5 USDC, le résultat de cette alerte, les scores cumulés des relevés et prévisions, et le solde de tes ventes déclarées (montants récupérés moins montants investis). Les résultats de toutes les alertes envoyées, même ignorées, sont vérifiés dans Gamma toutes les 15 minutes après la fin de la journée locale. Les anciennes alertes restent comptées même si leur prix initial manque.
- `positions-meteo` : une fiche par position déclarée, actualisée toutes les deux minutes. La fiche affiche en premier le montant récupérable pour toutes les parts et le bénéfice ou la perte après déduction du total payé. Elle distingue cette revente du montant récupérable si le pari gagne à l’échéance. Le nombre de parts reçues peut être saisi à l’entrée ; à défaut, le bot l’estime à partir du montant et du prix déclarés. Si la vente estimée atteint au moins +20 % et +0,50 USDC, le bot envoie une notification **Revente à examiner**. Le bouton **J'ai vendu / encaissé** permet de saisir le montant réellement récupéré et de clore le suivi. L'estimation ne garantit pas l'exécution ; le bot ne lit pas le portefeuille Polymarket.
- `meteo-tokyo`, `meteo-seoul`, `meteo-shanghai`, `meteo-paris`, `meteo-londres` et `meteo-madrid` : un tableau par ville dans la catégorie `🌤️ MÉTÉO · VILLES`.

Chaque tableau est un seul message actualisé environ toutes les 30 à 60 secondes, toute la journée. Il affiche l'heure locale, le dernier METAR ordinaire et le maximum observé à la station mentionnée dans les règles du marché, puis le pic horaire prévu par Open-Meteo au voisinage de cette station. La prévision est mise en cache dix minutes. Les cases sont triées par température dans un tableau que tu peux agrandir sur Discord. Chaque ligne affiche le volume échangé sur la case, sa cote et les prix d’achat par part, en vert pour OUI et en rouge pour NON. Chaque prix vient du carnet CLOB du côté correspondant. Une offre disponible à 99,9 ¢ apparaît à ce prix. Un tiret indique une valeur indisponible. Le pourcentage est le milieu du meilleur achat et de la meilleure vente, ou le dernier échange lorsque l'écart dépasse 10 centimes. Une cote indisponible n'est pas remplacée par un prix Gamma potentiellement périmé. Les cases sous le maximum déjà observé sont repérées. L'heure du carnet figure en bas du message. Les prix peuvent changer entre deux actualisations : seul le site Polymarket montre la cote courante au moment de la décision.

## Railway

Commande de démarrage : `python discord_app.py`. Variables nécessaires : `DISCORD_TOKEN`, `DISCORD_SIGNALS_CHANNEL_ID`, `DATA_DIR=/data`. Un volume monté sur `/data` conserve l'historique des alertes.

## Vérification locale

`PYTHONPATH=polymarket_weather_bot python3 -m unittest discover -s polymarket_weather_bot -q`

