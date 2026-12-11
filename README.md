# Alertes Polymarket : météo et traders

Le service Discord reste en lecture seule : aucun ordre réel ni simulation.

## Météo : cotes OUI/NON de 80 % à 99 %

Toutes les deux minutes, le bot découvre dans la catégorie météo Polymarket les événements actifs de température maximale quotidienne, quelle que soit la ville. Il lit pour chaque case les prix d'achat OUI et NON sur le CLOB et retient les prix compris entre 0,80 et 0,99 inclus. Le pourcentage affiché est une **cote achetable observée**, pas une prévision météorologique ni une probabilité validée par le bot. Cette version ne lit plus les METAR et ne compare pas les cotes à un modèle météo.

Au premier passage, `signaux-meteo` reçoit un récapitulatif du nombre de cases dans la plage et jusqu'à huit exemples lisibles. Ensuite, le salon reçoit une alerte quand une cote entre dans la plage ; un retour répété est limité à une alerte par case toutes les 30 minutes. `statut-meteo` donne le dernier scan et les nombres d'événements et de cotes suivis. `strategie-meteo` explique ces règles. Le volume Railway conserve l'état dans `DATA_DIR/weather_odds.json`.

Les prix peuvent bouger avant la lecture du message ; il faut revérifier le marché et son carnet. Les marchés fermés ou sans ordre accepté sont exclus. Les anciens salons de positions et bilan ne sont plus alimentés.

## Railway

Commande de démarrage : `python discord_app.py`. Variables nécessaires : `DISCORD_TOKEN`, `DISCORD_SIGNALS_CHANNEL_ID`, `DISCORD_STATUS_CHANNEL_ID`, `DATA_DIR=/data`. `DISCORD_STRATEGY_CHANNEL_ID` est facultatif si le salon stratégie actuel est conservé.

## Vérification locale

`PYTHONPATH=polymarket_weather_bot python3 -m unittest discover -s polymarket_weather_bot -q`

## Suivi des traders

Le même bot crée une catégorie `📈 TRADERS · SUIVI` sur le serveur Discord configuré. Elle contient `traders-alertes`, `traders-classement`, `traders-strategie` et `traders-statut`. L'identifiant du serveur peut être fourni par `DISCORD_GUILD_ID` ; sinon, le serveur Trading déjà configuré est utilisé. Le bot doit pouvoir gérer les salons pour créer cette catégorie.

La Data API v2 publique fournit le classement et l'activité. Toutes les six heures, le bot retient jusqu'à cinq portefeuilles présents dans les 100 premiers sur un mois et sur une semaine, avec un gain mensuel d'au moins 1 000 USDC, un gain hebdomadaire positif et au moins 50 000 parts échangées sur le mois. Ce volume est exprimé en parts et ne représente pas un capital investi ni un taux de rendement. Les comptes sélectionnés sont affichés dans `traders-classement`.

Toutes les cinq minutes, le bot lit les achats publics de ces portefeuilles et signale les nouveaux achats observés dans `traders-alertes`, sans filtre de cote ni de taille. Les exécutions d'un même pari détectées pendant le même scan sont regroupées. Le premier passage sert de point de départ et ne rediffuse pas leurs anciens paris. L'historique de déduplication est conservé dans `DATA_DIR/trader_watch.json`. L'heure et le prix indiqués sont ceux de la transaction publiée, qui peut arriver avec retard ; ils ne sont pas une cote disponible pour l'utilisateur. Aucune transaction ou simulation n'est créée.
