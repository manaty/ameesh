# Exception de relecture signée par l'owner (#10138)

L'owner peut admettre **un** lot précis sur un seul avis indépendant plus la CI
complète du paquet, l'avis de la seconde famille venant après la fusion.
Le demandeur l'écrit comme une ligne exacte de la question, dans le document
que l'owner signe :

```
ameesh decide ask --lot <id> --needs-signature --option a="un avis + CI complète" --option b="deux avis" \
  --question "… 
review-exception/1 lot=<id> sha=<tête gelée, 40 hex> reviews=1 after=<famille due après fusion> grant=a until=<UTC YYYY-MM-DDTHH:MM:SSZ>"
```

- `decide ask` refuse une ligne inexacte, un autre lot, ou une échéance passée ou à plus de 72 h. La signature devient alors obligatoire.
- La porte (`merge_queue.review_gate`) abaisse 2 à 1 seulement pour une réponse **signée** (preuve revérifiée), non remplacée, dont l'option est dans `grant`, sur la tête gelée exacte `sha`, avant `until`.
- Comme le repli #6990, elle est réservée à une admission de paquet (CI complète). Une fusion directe garde ses deux avis.
- Jamais levés : un verdict bloquant, un plancher de production, l'indépendance de l'avis restant, une famille `after` exclue du lot.
- Une tête regelée demande une nouvelle décision.
- À l'admission, la porte écrit `review-exception:#10138:{…}` au journal du lot. Après fusion, `review_lot` ouvre la relecture de la famille `after` sur la fusion, par le chemin du repli #6990.

## Périmètre : seules les décisions qui portent la déclaration

Le mécanisme ne lit qu'une ligne `review-exception/1` exacte. Une décision écrite en prose, même signée et même explicite sur le lot, la tête et l'option, n'abaisse rien : la porte garde ses deux avis. On n'interprète pas de prose, parce qu'une exception de porte doit se vérifier mécaniquement.

C'est le cas de la décision d'origine **#249585** (nexlink #10135, tête 8406757489a4, option a signée le 09/12) : rédigée en prose avant ce mécanisme, elle ne porte pas de déclaration. Elle a été appliquée par la voie manuelle du canon §7 : fusion par le pilote à la tête gelée (`--match-head-commit`), en citant la décision, écart signalé à l'auditeur. #10135 est livré. Le mécanisme couvre les décisions **suivantes**, rédigées avec la ligne ci-dessus. (Arbitrage du périmètre à la suite de l'avis bloquant de mty-amh-impl-11 sur le gel 4d048d74e56b.)
