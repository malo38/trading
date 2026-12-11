# Bot météo Polymarket — simulation

Le bot suit les marchés de température maximale quotidienne de Tokyo (RJTT), Séoul (RKSI), Shanghai (ZSPD), Paris (LFPB), Londres (EGLC) et Madrid (LEMD). Il ne passe aucun ordre réel.

## Créneaux (heure de Paris)

- 12 h–13 h 40 : Tokyo, Séoul, Shanghai.
- 19 h–22 h : Paris, Londres, Madrid.

Toutes les deux minutes, le bot lit les METAR ordinaires de la station prévue par les règles du marché. Les SPECI sont exclus. Il prend le maximum observé, applique l'arrondi du marché, puis cherche les cases déjà dépassées. Il simule l'achat de NON uniquement si une offre récente et suffisante est disponible dans le carnet. Le prix d'entrée est calculé sur cette offre, avec une estimation prudente des frais et du taux EUR/USD.

Capital fictif initial : 50 €. Mise cible : 5 €. Maximum 2 nouvelles positions par jour français, 3 positions ouvertes, 1 par ville et date. Résultat enregistré seulement après résolution officielle du marché. Les relevés peuvent être corrigés ; aucune position n'est garantie.

## Discord

- statut-meteo : état du bot et dernier scan.
- signaux-meteo : simulations automatiques et motif.
- positions-meteo : positions fictives en cours.
- bilan-meteo : gains et pertes à la résolution.
- strategie-meteo : explication complète.

## Railway

Commande de démarrage : `python discord_app.py`. Variables : `DISCORD_TOKEN`, `DISCORD_SIGNALS_CHANNEL_ID`, `DISCORD_STATUS_CHANNEL_ID`, `DISCORD_POSITIONS_CHANNEL_ID`, `DISCORD_BILAN_CHANNEL_ID`, `DATA_DIR=/data`. Dépendances dans `requirements.txt`.

Tests : `PYTHONPATH=. python3 -m unittest -v test_weather_strategy.py`.
