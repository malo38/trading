# Bot météo Polymarket — simulation uniquement

Ce service Railway surveille les marchés de température maximale de Paris, Londres, Madrid, Tokyo, Pékin et Buenos Aires. Il lit les prix Polymarket et les prévisions météo, puis envoie en message privé Discord au propriétaire de l'application une proposition fictive avec les boutons **Simuler** et **Passer**. Seul un clic sur Simuler enregistre une position. Après la résolution officielle, il annonce le gain ou la perte simulés et le cumul. Aucun ordre réel n'est placé.

## Déploiement

- Source : `discord_app.py` et `weather_scan.py`.
- Commande Railway : `python discord_app.py`.
- Jeton Discord : variable Railway `DISCORD_TOKEN` (ne jamais le mettre dans GitHub).
- Stockage persistant : volume monté sur `/data` et variable `DATA_DIR=/data`.
- Par défaut, les alertes arrivent en message privé au propriétaire de l'application Discord. Pour un salon précis, définir aussi `DISCORD_CHANNEL_ID` et `DISCORD_OWNER_USER_ID`.

Le bot scanne au démarrage puis toutes les 30 minutes. Il propose au plus trois alertes par date et une par capitale. La mise fictive est de 2 $. Le prix et la météo sont revérifiés au clic. Les positions et alertes sont enregistrées dans le volume. Les anciennes commandes de trading XAUUSD/EURUSD sont retirées au démarrage.

## Modèle et limites

La règle expérimentale examine « No » quand « Yes » coûte entre 75 et 95 %, que le pic prévu est dans 1 à 12 heures et que l'écart estimé dépasse une réserve de frais et une marge de 5 points. Les données viennent de Gamma, CLOB, Aviation Weather Center et Open-Meteo Ensemble. Le résultat vient de l'API officielle de résolution de Polymarket. La stratégie et les prévisions ne sont pas encore calibrées ; aucun rendement n'est garanti. Seuls les marchés avec station de résolution clairement vérifiable sont analysés.

Un scan manuel : `python weather_scan.py --cities paris london`. Le bot doit rester actif sur Railway pour continuer à envoyer les notifications lorsque l'ordinateur est éteint. Le compte Railway est actuellement en période d'essai : vérifier son solde pour maintenir le service actif au-delà de l'essai.
