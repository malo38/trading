# Alertes météo Polymarket

Bot Discord de lecture seule : il repère les marchés de température maximale quotidienne dont une case est déjà dépassée par un relevé METAR ordinaire publié. Il indique quand examiner `NON` et donne un prix indicatif tiré du carnet. Il ne passe aucun ordre, ne crée aucune simulation et ne suit aucune position.

## Fonctionnement

- Villes : Tokyo (RJTT), Séoul (RKSI), Shanghai (ZSPD), Paris (LFPB), Londres (EGLC), Madrid (LEMD).
- Scan toutes les 2 minutes, de 12 h à 13 h 40 pour les villes asiatiques et de 19 h à 22 h pour les villes européennes, heure de Paris.
- Lit les règles et la source de résolution de l'événement Polymarket, puis les METAR ordinaires de la station désignée. Exclut les SPECI, utilise la température en dixièmes dans la remarque `T` quand elle existe et applique l'arrondi du marché.
- Vérifie que le marché accepte encore les ordres et que le carnet `NON` contient une offre récente suffisante. Le prix moyen est illustré pour un ordre hypothétique de 5 USDC, uniquement pour situer le niveau du marché.
- Envoie au plus une alerte par ville et par date. L'historique des alertes est conservé dans `DATA_DIR/weather_alerts.json`.

Le relevé ou le carnet peuvent être corrigés ou changer après une alerte. L'utilisateur vérifie la source et le prix au moment de sa décision.

## Discord

- `alertes-cotes` : alerte avec relevé, pourcentage de la case, meilleurs prix d'achat OUI et NON, et lien du marché.
- `meteo-tokyo`, `meteo-seoul`, `meteo-shanghai`, `meteo-paris`, `meteo-londres` et `meteo-madrid` : un tableau par ville dans la catégorie `🌤️ MÉTÉO · VILLES`.

Chaque tableau est un seul message actualisé environ toutes les 30 à 60 secondes, toute la journée. Il affiche l'heure locale, le dernier METAR ordinaire et le maximum observé à la station mentionnée dans les règles du marché, puis le pic horaire prévu par Open-Meteo au voisinage de cette station. La prévision est mise en cache dix minutes. Chaque case montre le pourcentage du marché et les meilleurs prix d'achat OUI/NON en centimes, tirés du carnet CLOB. Le pourcentage est le milieu du meilleur achat et de la meilleure vente, ou le dernier échange lorsque l'écart dépasse 10 centimes. Une cote indisponible n'est pas remplacée par un prix Gamma potentiellement périmé. Les cases sous le maximum déjà observé sont repérées. L'heure du carnet figure en bas du message. Les prix peuvent changer entre deux actualisations : seul le site Polymarket montre la cote courante au moment de la décision.

## Railway

Commande de démarrage : `python discord_app.py`. Variables nécessaires : `DISCORD_TOKEN`, `DISCORD_SIGNALS_CHANNEL_ID`, `DATA_DIR=/data`. Un volume monté sur `/data` conserve l'historique des alertes.

## Vérification locale

`PYTHONPATH=polymarket_weather_bot python3 -m unittest discover -s polymarket_weather_bot -q`

