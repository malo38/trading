# Alertes météo Polymarket

Bot Discord de lecture seule : il repère les marchés de température maximale quotidienne dont une case est déjà dépassée par un relevé METAR ordinaire publié. Il indique quand examiner `NON` et donne un prix indicatif tiré du carnet. Il ne passe aucun ordre, ne crée aucune simulation et ne suit aucune position.

## Fonctionnement

- Villes : Tokyo (RJTT), Séoul (RKSI), Shanghai (ZSPD), Paris (LFPB), Londres (EGLC), Madrid (LEMD).
- Scan toutes les 2 minutes, de 12 h à 13 h 40 pour les villes asiatiques et de 19 h à 22 h pour les villes européennes, heure de Paris.
- Lit les règles et la source de résolution de l'événement Polymarket, puis les METAR ordinaires de la station désignée. Exclut les SPECI, utilise la température en dixièmes dans la remarque `T` quand elle existe et applique l'arrondi du marché.
- Vérifie que le marché accepte encore les ordres et que le carnet `NON` contient une offre récente suffisante. Le prix moyen est illustré pour un ordre hypothétique de 5 USDC, uniquement pour situer le niveau du marché.
- Envoie au plus une alerte par ville et par date. L'historique des alertes et l'identifiant du message de statut sont conservés dans `DATA_DIR/weather_alerts.json`.

Le relevé ou le carnet peuvent être corrigés ou changer après une alerte. L'utilisateur vérifie la source et le prix au moment de sa décision.

## Discord

- `signaux-meteo` : alerte avec relevé, raison et lien du marché.
- `statut-meteo` : état du bot et dernier scan.
- `strategie-meteo` : explication de la méthode.

## Railway

Commande de démarrage : `python discord_app.py`. Variables nécessaires : `DISCORD_TOKEN`, `DISCORD_SIGNALS_CHANNEL_ID`, `DISCORD_STATUS_CHANNEL_ID`, `DATA_DIR=/data`. Un volume monté sur `/data` conserve l'historique des alertes.

## Vérification locale

`PYTHONPATH=polymarket_weather_bot python3 -m unittest discover -s polymarket_weather_bot -q`

## Suivi des traders

Le même bot crée une catégorie `📈 TRADERS · SUIVI` sur le serveur Discord configuré. Elle contient `traders-alertes`, `traders-classement`, `traders-strategie` et `traders-statut`. L'identifiant du serveur peut être fourni par `DISCORD_GUILD_ID` ; sinon, le serveur Trading déjà configuré est utilisé. Le bot doit pouvoir gérer les salons pour créer cette catégorie.

La Data API v2 publique fournit le classement et l'activité. Toutes les six heures, le bot retient jusqu'à cinq portefeuilles présents dans les 100 premiers sur un mois et sur une semaine, avec un gain mensuel d'au moins 1 000 USDC, un gain hebdomadaire positif et au moins 50 000 parts échangées sur le mois. Ce volume est exprimé en parts et ne représente pas un capital investi ni un taux de rendement. Les comptes sélectionnés sont affichés dans `traders-classement`.

Toutes les cinq minutes, le bot lit les achats publics de ces portefeuilles et signale les nouveaux achats observés dans `traders-alertes`, sans filtre de cote ni de taille. Les exécutions d'un même pari détectées pendant le même scan sont regroupées. Le premier passage sert de point de départ et ne rediffuse pas leurs anciens paris. L'historique de déduplication est conservé dans `DATA_DIR/trader_watch.json`. L'heure et le prix indiqués sont ceux de la transaction publiée, qui peut arriver avec retard ; ils ne sont pas une cote disponible pour l'utilisateur. Aucune transaction ou simulation n'est créée.
