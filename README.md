# Bot Discord trading : XAUUSD et EURUSD

## Mettre à jour le bot

1. Dans ton dépôt GitHub, ouvre le dossier `trading` utilisé par Railway.
2. Remplace son `bot.py` par le `bot.py` de ce dossier.
3. Remplace aussi `requirements.txt` par celui de ce dossier.
4. Attends que Railway termine le nouveau déploiement et vérifie ses logs : `Connecté en tant que ...` doit apparaître.
5. Dans Discord, essaie `/aide`, puis `/prix`.

Ne mets jamais ton token Discord dans GitHub. La variable `DISCORD_TOKEN` doit rester dans les variables Railway.

## Alertes

- `/alerte ajouter` : choisis XAUUSD ou EURUSD, puis saisis le prix à surveiller. Tu peux ajouter une note.
- `/alerte liste` : vois tes alertes encore actives.
- `/alerte supprimer` : retire une alerte par son numéro, ou toutes si tu laisses le numéro vide.

Le bot choisit automatiquement « au-dessus » ou « en-dessous » selon le cours actuel. Une alerte est envoyée une fois, par message privé ; si tes messages privés sont fermés, elle est envoyée dans le salon où tu l'as créée. Le bot doit rester allumé sur Railway pour surveiller les prix.

## Tableau de bord et configurations

La commande `/tableau` ouvre un message privé à boutons, même si elle est lancée dans un salon. Elle permet de consulter le journal, les statistiques et les cours, de préparer un trade dans un formulaire, de créer une alerte et d'activer ou suspendre la surveillance des configurations. Le formulaire « Préparer un trade » montre les niveaux et le ratio risque/gain ; il n'ouvre aucune position et n'ajoute rien au journal.

Quand la surveillance est activée, le bot relève les prix tant que le marché est ouvert. Après 32 relevés continus, il signale un franchissement confirmé pendant deux relevés du plus haut ou du plus bas des 30 relevés précédents, si la moyenne des 10 derniers relevés va dans le même sens que celle des 30 derniers. Il envoie au plus un message par paire et par sens toutes les deux heures. Ce sont des observations pour regarder le graphique M15 et vérifier les niveaux dans MT5, pas des ordres ni une stratégie dont la rentabilité a été démontrée.

La surveillance utilise les mêmes sources de prix indicatifs que les alertes. Elle manque les mouvements qui se produisent entre deux relevés. Elle demande des messages privés Discord ouverts. Les relevés et préférences sont sauvegardés dans des fichiers JSON : un volume Railway est nécessaire pour les conserver après un redéploiement.

## Sources et limites

XAUUSD utilise [Gold API](https://gold-api.com/faqs), un cours spot gratuit sans clé. EURUSD utilise par défaut `EURUSDT` de Binance, qui est **une approximation** du cours EUR/USD. Pour un cours EUR/USD plus adapté, crée une clé gratuite Twelve Data et ajoute-la dans Railway sous `TWELVEDATA_KEY`. La clé gratuite Twelve Data ne donne pas accès au cours de l'or ; le bot conserve Gold API pour XAUUSD.

Les prix sont relevés à intervalles, pas en continu. Un mouvement bref peut donc passer inaperçu. Les alertes servent de repère : vérifie toujours le cours bid/ask et l'exécution dans MT5. Aucun ordre n'est passé automatiquement.

Les alertes et le journal sont stockés dans des fichiers JSON. Sans volume persistant Railway, ils peuvent disparaître après un redéploiement. Si tu as un volume monté sur `/data`, ajoute `DATA_DIR=/data` dans les variables Railway.
