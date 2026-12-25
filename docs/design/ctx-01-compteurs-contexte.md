# Contrat des compteurs de contexte — `ameesh-context/1`

| Champ | Valeur |
|---|---|
| **Version** | `ameesh-context/1`, révision 10 |
| **Statut** | révision 10 (défaut de plafond de contexte Codex à 100 000, #11123) ; stable à la fusion après verdict |
| **Date** | 2026-10-29 ; révision 2 du 2026-11-06 (`compact_tokens`) ; révision 3 du 2026-11-06 (`C_peak`, compactions Codex) ; révision 4 du 2026-11-09 (série par étape, #6433) ; révision 5 du 2026-11-15 (bloc `counts`, #7463/#7468) ; révision 6 du 2026-12-05 (revalidation au head 1.89.0 : précédence de la fiche canon #7674, marge de rotation #7825, profil publié CTX-03b, bloc `adapter` #6662, rôles #7792, modules CTX-04/05/06 livrés) ; révision 7 du 2026-12-05 (#9852 : provenance de tous les réglages et réserves publiées, cumul Codex du tour, version de harnais/partiel/sous-agents au corpus) ; révision 8 du 2026-12-06 (#9920 : la décision résidente lit la fenêtre du modèle principal effectif et n'invente ni après de compaction, ni nouvelle demande, ni rotation sur un avant non remesuré ; garde bornée d'un tour) ; révision 9 du 2026-12-21 (#10958 : pour Codex, le seuil de jetons cumulés de session ne déclenche plus la rotation ; la taille du contexte du dernier appel la juge, l'alerte `session_too_big` garde `S_hist`) ; révision 10 du 2026-12-25 (#11123 : plafond par défaut de Codex 100 000, rotation dès 95 000 ; mesure de 7 jours dans l'étude 11123) |
| **Source** | plan `e18` (CTX-01), `conversation:smichea:2026-10-17:roadmap-gestion-contexte` ; découpage #4510 ; relance par la décision owner #244783 a du 2026-12-05 |
| **Base de code** | `main` `a897089de` (release 1.89.0, 2026-12-05 10:01) ; canon appliqué `home @ 96217b9e9b11` |
| **Classe** | documentation/contrat ; lots classés **sensible** (runner, reprise de session, comptabilité) : avis d'une autre famille, aucune configuration appliquée |
| **Portée** | spécification, revalidation (r6), instrumentation de mesure (r7, #9852), requalification de la source de la fenêtre de la décision résidente (r8, #9920), exception Codex du seuil de session (r9, #10958) et défaut de plafond de contexte Codex à 100 000 (r10, #11123) : r1–r9 ne modifiaient aucun seuil, r10 ne change que le défaut par harnais de `context_max_tokens`, ni schéma, ni mesure, ni décision |

Ce document fixe le **sens** des mesures de contexte avant toute modification de
seuil. Il ne remplace ni les décisions 0018 (rotation), 0025 (session par lot)
ni L81 (entretien résident), et ne rouvre aucun de leurs mécanismes. Les lots
CTX-02 à CTX-06 l'ont implémenté (modules et tests livrés, §10) ; ce lot-ci
borne le contrat, le revalide au head 1.89.0 et nomme ce qui reste inconnu ou
non publié. La décision owner #244783 a du 2026-12-05 relance CTX-01 puis
CTX-02 en spécification et mesure, sans changement de seuil ; CTX-03 à CTX-06
restent sous décision ultérieure.

Mots normatifs : **DOIT**, **NE DOIT PAS**, **PEUT**. Les valeurs datées et les
fenêtres observées sont des **faits de runtime**, pas un catalogue universel.

---

## 1. Décision en une page

1. **Huit grandeurs principales** : entrée du dernier appel (`C_last`), pic
   d'entrée du tour (`C_peak`, entrée maximale d'un appel du fil principal),
   occupation projetée du prochain (`C_next`, décomposée en entrée projetée
   `C_next_input` et occupation avec réserve de sortie), entrées cumulées du
   tour (`R_turn`), entrées cumulées de la session (`R_session`), sortie (`O`),
   durée (`D`) et coût (`Cost`). `O_last`, sortie du dernier appel, alimente la
   projection et ne se confond pas avec `O`. Aucune grandeur ne peut servir à
   la place d'une autre. `C_peak` est le pic **réellement atteint** : une
   compaction native peut faire retomber `C_last` après coup, et le pic d'avant
   reste alors la mesure qui compte pour juger l'entretien de fenêtre.
2. **`context_max_tokens` n'est pas un budget de relecture** : depuis #2336, il
   plafonne `C_last`, la taille du contexte du dernier appel du fil principal
   (fenêtre), cache lu **et** écrit compris. Un budget cumulé de relecture est
   une autre grandeur, et une autre décision (CTX-04).
3. **`session_max_tokens` est une garde de taille de session**, pas une
   fenêtre : elle compare la somme `S_hist` des `input_tokens + output_tokens`
   des tours de la session à un seuil par harnais (#4448). Sa convention de
   cache est hétérogène selon le harnais ; elle n'est pas comparable d'un
   harnais à l'autre. Depuis #10958, pour Codex, ce cumul ne déclenche plus la
   rotation : elle se juge sur le contexte du dernier appel
   (`context_rotation_due`) ; `S_hist` ne porte plus que l'alerte
   `session_too_big`.
4. **Une fenêtre inconnue reste inconnue** : elle ne se reprend jamais du
   modèle précédent, d'un modèle auxiliaire, du catalogue ou d'une valeur par
   défaut. Sans fenêtre, aucune décision en pourcentage ni compaction
   automatique : seul le plafond absolu de `C_last` et les gardes legacy
   s'appliquent.
5. **Une compaction n'est réussie que si le harnais publie l'après** ; une
   commande `/compact` n'est pas une preuve. Sans `post_tokens`, la mesure
   reste l'avant, marquée incomplète : elle ne fonde ni nouvelle demande ni
   rotation pendant le passage qui suit la compaction. La mesure du tour
   suivant tranche ; si un tour entier passe sans remesure, le plafond dur
   juge l'avant comme seule mesure disponible (garde bornée), jamais
   immédiatement.
6. **Le budget cumulé clôture, la fenêtre entretient** : budget cumulé →
   clôture sûre au point sûr, même session ; occupation de fenêtre →
   compactage/renouvellement qualifié ; frontière de lot ou changement
   d'identité → politique dédiée ; garde de sécurité → priorité absolue.
7. **Compatibilité stricte** : les noms, valeurs, défauts et surcharges legacy
   (`context_max_tokens`, `session_max_tokens`, `session_too_big`,
   `resident_reread_max`) gardent leur comportement. Les valeurs par défaut
   documentées au §5 sont celles du contrat ; seul le défaut par harnais de
   `context_max_tokens` est ajusté par lot mesuré (r10 : Codex 100 000,
   #11123), sans changer le schéma ni la mesure. Les noms cibles sont des
   alias de télémétrie/documentation, pas une migration.
8. **Revalidé au head 1.89.0** : la fiche du canon passe avant le réglage de
   l'agent pour `context_max_tokens` (#7674) ; le réglage de l'agent
   `session_max_tokens` passe avant le canon (#5250) ; la rotation entre deux
   tours part du plafond moins 5 % (#7825) et sa mesure survit au redémarrage
   de l'exécuteur, tandis que la clôture du tour en vol garde le plafond
   entier. Les modules CTX-02 à CTX-06 sont livrés et désactivés par défaut ;
   le détail des écarts, de la couverture et des inconnues est en §10.

---

## 2. Grandeurs du contrat

### 2.1 Table normative

Chaque grandeur a une **unité**, un **périmètre**, une **source**, une
**convention de cache**, une **remise à zéro**, une **règle de déduplication**
et un **comportement d'absence**. Une valeur absente est `null`/`unknown`, avec
une raison et une provenance ; elle n'est jamais remplacée par `0` ni par une
valeur supposée.

#### Mesures de contexte

| Id | Grandeur | Unité | Périmètre | Source | Cache | Remise à zéro | Déduplication | Absence |
|---|---|---|---|---|---|---|---|---|
| `C_last` | entrée du dernier appel au modèle | jetons | un appel du **fil principal** | flux du harnais (usage de l'appel) ; Codex : journal de session du fil | Claude : entrée + cache lu + cache écrit ; Codex : entrée (cache inclus) ; DeepSeek/ACP : entrée + cache lu | à chaque appel ; dernière valeur du tour | un appel = un `call_id` quand il existe ; blocs répétés d'un même message comptés une fois ; Codex : un `last_token_usage` par tour | `null` + `context_unknown` ; jamais `0` ; jamais la valeur du modèle précédent |
| `C_peak` | entrée maximale d'un appel pendant le tour | jetons | un tour, **fil principal** | max des `C_last` des appels du tour ; Codex : chaque `last_token_usage` du journal, pas seulement le dernier | même convention que `C_last` | au début du tour | un appel une fois ; Codex : un `token_count` par appel, jamais la somme | `null` + `context_unknown` (et le motif du journal) ; un pic incomplet est `partial` ; sans compaction et à appels croissants, `C_peak = C_last` |
| `O_last` | sortie du dernier appel | jetons | dernier appel du fil principal | usage de l'appel (`output_tokens` / `outputTokens` ; Codex : `last_token_usage.output_tokens`) | sans objet (sortie) | à chaque appel ; dernière valeur du tour | un appel compté une fois ; jamais `O` du tour | `null` + `output_unknown` ; ne jamais remplacer par `O` du tour ni par `0` |
| `C_next` | occupation projetée du prochain appel | jetons | prochain appel du fil principal | **dérivée** : `C_next_input` + réserve de sortie du prochain appel (§2.3) | idem `C_last` pour la part déjà mesurée | à chaque appel | ne pas ajouter ce qui est déjà dans `C_last` ; `O_last` une seule fois ; `O` du tour jamais | `null` si `O_last` ou une composante est inconnue ; `C_next_input` peut rester connu ; intervalle possible, jamais un point supposé |
| `R_turn` | entrées cumulées du tour | jetons | un tour, fil principal | somme des entrées des appels du tour | Claude/DeepSeek/ACP : entrée + cache lu, **hors cache écrit** ; Codex : entrée (cache inclus) | au début du tour | un appel une fois ; cumuls Codex en delta | `null` si le tour n'a aucune mesure ; somme partielle marquée `partial` |
| `R_session` | entrées cumulées de la session | jetons | session courante | cumul des `R_turn` de la session | même convention que `R_turn` ; l'alerte résidente L81 mesure `R_session_L81` (cache écrit inclus), cas distinct (§5.3) | nouvelle session / rotation | jamais la somme de relevés cumulés | `null` sans session ou sans tour mesuré ; pas de reprise d'une valeur supposée |
| `W` | fenêtre du modèle effectif | jetons | profil `(modèle, harnais, version, mode, rôle)` | métadonnée runtime du harnais (ex. `modelUsage.contextWindow`, `modelContextWindow`, `usage_update.size`) | sans objet | changement de profil ; redémarrage si la métadonnée n'est pas re-annoncée | une entrée = un modèle ; ne pas sommer plusieurs modèles | `null` + `window_unknown` ; jamais une fenêtre auxiliaire ou précédente |
| `S_hist` | taille legacy de session (`session_max_tokens`) | jetons | session courante | grand livre `turn_costs` (`sum(input_tokens + output_tokens)`) ; compteur vivant de même somme | **hétérogène** : Claude/DeepSeek entrée non cachée ; Codex entrée cache inclus ; cache écrit exclu | nouvelle session / rotation ; relue du grand livre à la reprise du worker | Codex : côté compteur vivant, dernier relevé cumulé du fil (max), jamais la somme des relevés ; côté grand livre, somme des deltas par tour, qui donne le même total ; autres : somme des tours | `null` sans tour inscrit ; seuil : canon par harnais, sinon valeur commune |

**Série par étape (#6433, optionnelle).** Le document publie en plus un bloc
`series` pour les harnais qui donnent l'usage de **chaque** appel dans le flux
(dsh/ACP par `status`/`step_end`, Claude par message dédupliqué). Il ne
remplace aucune mesure principale : il rend lisible la **forme** de la
croissance, que `C_peak` et `R_turn` seuls ne peuvent pas distinguer.

| Champ | Contenu |
|---|---|
| `steps` | nombre d'appels retenus du fil principal (entier, `0` sans appel observé, `null` + `no_step_stream` quand le harnais ne publie pas l'usage par appel dans son flux, cas de `codex exec`) ; un tour borné en mémoire (`counts.dropped` > 0) ne garde que les appels retenus, donc un minorant |
| `C_first` | contexte du **premier** appel du fil principal, même convention que `C_last` ; `null` + `no_call` sans appel |
| `dC_max` | plus forte **croissance positive** de `C_last` entre deux appels successifs ; une baisse (compaction) n'est pas une croissance ; `null` + `no_growth` sans croissance positive, `no_successive_calls` avec moins de deux appels, `context_unknown` si aucune paire n'est lisible ; `partial` quand une paire est illisible, le maximum connu étant alors un minorant |
| `dC_max_rank` | rang 1-based de l'appel qui termine cette croissance (celui dont le contexte est le plus grand) ; `null` sans croissance |

Le journal Codex n'alimente pas la série : il ne porte pas la chronologie des
appels, seulement le pic du tour. Une valeur absente reste `null` avec sa
raison (§2.4), jamais `0`. Le corpus de rejeu recopie le bloc quand il est
publié ; un corpus antérieur le laisse `null` avec `not_published`.

#### Tailles textuelles observées (#7463, contrat r5)

Le bloc additif `counts` contient `tool_calls` (outils commencés, ou résultats
sans début observé), `tool_output_chars` (somme), `tool_output_max_chars`
(maximum d'un résultat), `tool_output_chars_by_tool` (somme par nom d'outil),
`assistant_chars` (texte assistant, hors copie finale du harnais), `steps` et
`context_first_chars`. Les tailles sont des caractères Python, pas des octets
ni des jetons. Aucun contenu ni argument d'outil n'est ajouté à l'observation.

Claude compte les résultats `tool_result` du fil principal et déduplique les
blocs texte assistant par id de message et empreinte éphémère ; Codex compte
les résultats des `item.completed` du flux `exec` et des notifications
`item/completed` de `codex app-server` (le driver résident ramène les clés
camelCase à la même forme), et chaque item terminé comme une étape
approximative ; dsh compte `tool_result`, relié à `tool_call` par `callId`, et
les fins d'étape. `counts.steps` reste distinct de `series.steps`, fondé sur
l'usage par appel. Le texte assistant exclut le raisonnement et les images.

Le runner mesure `context_first_chars` sur la consigne composée effectivement
remise au harnais (`resume + prompt`), sans prétendre mesurer les instructions
internes, outils ou historique que le harnais y ajoute. Cette mesure ne dépend
pas du harnais : un harnais hors des trois conventions (ACP) ne publie pas les
tailles de flux, mais garde `context_first_chars` ; sans mesure, ce champ vaut
`null`. Les flux pris en charge sans outil rendent zéro et une table vide ;
les corpus anciens rendent `null`. Les noms d'outil sont bornés et filtrés ;
les noms non valides deviennent `unknown`, le surplus `other` (128 noms).
Les index de déduplication sont bornés à `MAX_CALLS` ; au-delà, les doublons
peuvent être recomptés. Une interruption conserve les tailles reçues comme
minorants (`turn_interrupted` dans les raisons du document). Une troncature
faite par le harnais en amont reste une limite de cette mesure du flux.

Le corpus et `cost turns --over` exportent ces seuls compteurs sur liste
blanche ; le bloc est optionnel pour relire les corpus antérieurs.

#### Temps et coût

| Id | Grandeur | Unité | Périmètre | Source | Remise à zéro | Déduplication | Absence |
|---|---|---|---|---|---|---|---|
| `O` | jetons de sortie du tour | jetons | un tour | usage du harnais | début du tour | une fois par appel | `null` si aucun usage de sortie |
| `D` | durée du tour | secondes | un tour | horloge de l'exécuteur | début du tour | une mesure par tour | `null` si le tour n'a pas été chronométré |
| `Cost_turn` | coût imputé du tour | USD | un tour | harnais (`total_cost_usd` en delta) ou barème local | début du tour | delta d'un cumul, jamais le cumul | `null`/`void` si aucun prix ou mesure ; jamais `0` par défaut |
| `Cost_session` | coût imputé de la session | USD | session | cumul des tours / `cost_total` du harnais | nouvelle session / changement de compte | delta du cumul | `null` si le cumul n'est pas lisible |

`Cost_turn` est une **imputation au barème**, pas une facture : pour un compte
au forfait, ce n'est pas un montant d'API réellement facturé. Un coût de
forfait, un cache et une estimation ne sont jamais présentés comme des dollars
d'API. Le champ de provenance (`cost_basis`) vaut `api-list`,
`subscription-imputed` ou `unknown` ; il est obligatoire dès qu'un coût est
publié.

### 2.2 Définitions par harnais

Les clés de flux sont normalisées par `adapters.usage_tokens` ; les formules
ci-dessous sont celles de `adapters.reread_tokens` et
`adapters.context_tokens`, étendues par le contrat.

| Harnais | Entrée | Cache lu | Cache écrit | `C_last` | `R_turn` |
|---|---|---|---|---|---|
| Claude (stream-json) | `input_tokens` | `cache_read_input_tokens` | `cache_creation_input_tokens` | entrée + cache lu + cache écrit | entrée + cache lu (**hors** écrit) |
| Codex (exec / app-server) | `input_tokens` (cache **inclus**) | `cached_input_tokens` (sous-ensemble) | — | `input_tokens` (ou `max(input, cached)` si l'entrée manque) | `input_tokens` (cache inclus) |
| DeepSeek (dsh) | `inputTokens` | `cacheReadTokens` | — | entrée + cache lu | entrée + cache lu |
| ACP (générique) | `inputTokens` / `used` | `cacheReadTokens` (0 dans le pont actuel) | — | entrée du dernier `usage_update` (`used`) | entrée + cache lu |

Règles :

* **Claude** : `cache_creation_input_tokens` est une **écriture** de cache. Elle
  appartient à `C_last` (le prompt du dernier appel l'a payée) mais pas à
  `R_turn` (ce n'est pas une relecture) ; le grand livre la porte séparément
  (`cache_write_tokens`).
* **Codex** : `input_tokens` inclut déjà `cached_input_tokens`. Ne jamais
  additionner les deux : `C_last = input_tokens`, pas `input + cached`.
* **Codex, journal de session** : `codex exec --json` ne publie pas d'usage
  d'appel (seulement le cumul de `turn.completed`) ; `C_last` et `O_last` se
  lisent dans le `last_token_usage` du `token_count` du tour, borné par le
  `task_started` du même tour. Le journal ne remplace pas `R_turn` : il ne
  porte pas le cumul du tour. `C_peak` se lit dans **tous** les
  `last_token_usage` de la fenêtre du tour, pas seulement le dernier : c'est
  le maximum des entrées d'appel, et il reste lisible quand une compaction a
  fait retomber `C_last`. Les compactions se lisent au même endroit : l'item
  de rollout `compacted` et l'événement `context_compacted` prouvent une
  compaction réussie ; un `compaction_trigger` (demande) n'en est pas une
  (§4.2). Un `token_count` sans contexte lisible **garde sa place** dans la
  chronologie : il peut séparer deux compactions, et il rend le pic
  `partial` (raison `call_usage_unknown`) au lieu de le présenter comme
  mesuré ; une frontière de compaction ne saute jamais par-dessus pour
  emprunter le contexte d'un autre appel. Un tour sans relevé garde `null` +
  `context_unknown` avec son motif (`no_call`, `journal_missing`,
  `turn_not_in_journal`, `last_token_usage_missing`) ; l'usage d'un tour
  précédent n'est jamais repris.
* **DeepSeek/ACP** : pas de champ d'écriture de cache dans le contrat actuel ;
  un harnais qui en publierait un devrait être qualifié avant d'être agrégé.
* **`O_last`** : `output_tokens` (Claude, Codex `last_token_usage`) ou
  `outputTokens` (DeepSeek). Le pont ACP actuel publie `output_tokens: 0`
  faute de champ de sortie : ce `0` n'est **pas** une mesure d'`O_last` ;
  `O_last` reste `unknown` tant que le harnais ne fournit pas une sortie
  explicite, et `C_next` n'est alors pas calculable.
* **Sous-agents** : leurs appels ne comptent ni dans `C_last`, ni dans
  `R_turn`, ni dans `R_session` du fil principal. Ils sont mesurés à part, pour
  information et coût, et ne sont jamais un point sûr du tour principal.
* **Session** : un relevé n'est valable que s'il porte la session courante.
  Un `C_last` ou un `R_turn` d'une autre session est `unknown` pour la
  décision : il n'est ni reporté ni additionné à la nouvelle session.
* **Comparaison** : deux jetons de deux harnais ne sont pas la même grandeur.
  Aucune addition ni aucun pourcentage ne mélange les conventions ci-dessus.
* **Chemin résident L81** : `resident_runner.turn_reread` additionne aussi le
  cache écrit ; c'est l'agrégat `R_session_L81` de l'alerte `resident_reread_max`, pas
  `R_turn`/`R_session` au sens du contrat. Tant que CTX-02 ne l'a pas normalisé, il est publié sous
  son nom legacy et ne doit pas être comparé à `R_turn`.

### 2.3 Occupation projetée du prochain appel (`C_next`)

`C_next` est une **estimation nommée**, pas une mesure. Elle sert à décider
d'un compactage ou d'un renouvellement *qualifié* (CTX-04/CTX-05), jamais à
présenter un budget cumulé comme un pourcentage de fenêtre.

La projection distingue deux choses :

```
C_next_input = C_last          (entrée du dernier appel, déjà dans l'historique)
             + O_last          (sortie du dernier appel, ajoutée à l'historique)
             + G_consigne      (nouvelle consigne et résultats d'outils attendus)
             + G_protocole_outils (croissance non déjà comptée dans C_last)
             + M_harnais       (marge déclarée par le harnais)

C_next       = C_next_input
             + O_reserve_next  (sortie maximale du prochain appel)
```

* `C_next_input` est l'**entrée projetée** du prochain appel : ce que le
  harnais va relire avant de générer. `C_next` est l'**occupation** de la
  fenêtre pendant le prochain appel, réserve de sortie comprise. Les deux sont
  publiées séparément : une décision « reste-t-il de la place pour la sortie ? »
  compare `C_next` à `W`, ou de façon équivalente `C_next_input` à
  `W - O_reserve_next`.
* **`O_last` n'est pas `O`.** `O` est la sortie cumulée du tour ; dans un tour
  à plusieurs appels, elle ne dit pas ce que le dernier appel a ajouté à
  l'historique. Seul `O_last` entre dans `C_next_input`. Exemple : `C_last`
  50 000, `O_last` 30 000, `G_consigne` 1 000, `O_reserve_next` 5 000 →
  `C_next_input` = 81 000, `C_next` = 86 000. La formule qui ignorerait
  `O_last` donnerait 56 000 et sous-estimerait la fenêtre de 30 000.
* **Pas de double comptage** : le prompt système, les schémas d'outils et
  l'historique déjà présents dans `C_last` ne sont pas ajoutés une seconde
  fois. `O_last` est ajouté une seule fois, comme croissance de l'historique
  depuis `C_last` ; `O` du tour n'est jamais ajouté. `G_protocole_outils` ne
  compte que la croissance, et vaut `0` avec la provenance `included` si le
  harnais l'a déjà incluse.
* **Absence** : `O_last` absent (harnais qui ne publie que l'usage du tour,
  tour interrompu, relevé partiel) → `C_next` et `C_next_input` sont `null` ou
  un intervalle explicitement borné ; jamais `O` du tour, jamais `0`. Une
  réserve `O_reserve_next` inconnue rend `C_next` `null`, mais peut laisser
  `C_next_input` connu.
* Aucune valeur numérique de réserve n'est fixée par ce lot : les profils les
  déclareront, avec leur source et leur date. Sans déclaration, `C_next` n'est
  pas calculable et aucune décision en pourcentage n'est prise.
* La projection ne remplace jamais `C_last` : un dépassement de `C_last` reste
  un dépassement dur.

### 2.4 Qualité et provenance

Chaque valeur publiée porte une qualité :

| Qualité | Sens |
|---|---|
| `measured` | clé d'usage présente dans le flux, appel principal, dédupliquée |
| `derived` | calculée à partir de mesures (`C_next`, `Cost_turn` au barème) |
| `fallback` | repli explicitement nommé (ex. relectures du dernier tour pour `C_last` absent) |
| `partial` | couverture incomplète (appels manquants, tour interrompu, compaction sans après) |
| `unknown` | aucune mesure ou métadonnée ; valeur `null`, avec raison |

Une valeur `fallback` ou `partial` **n'est pas** une valeur `measured` : elle
est nommée comme telle dans la télémétrie et dans toute décision qui l'utilise.
Le passage d'une qualité à une autre est daté et attribué au profil.

Ces règles d'absence sont celles du contrat et, depuis CTX-02a (#4829), celles
du normalisateur `context_metrics` : une clé absente rend `null` avec une
raison, jamais `0`. Deux `0` restent **structurels** et nommés : le cache écrit
d'un harnais qui n'a pas ce champ vaut `0` `derived` avec
`harness_without_cache_write`, et un pont ACP qui publie `output_tokens: 0`
par défaut laisse `O_last` inconnu (`output_unknown`). Les compteurs legacy du
grand livre gardent leur convention historique, y compris leurs `0` de
remplissage ; ils ne sont pas requalifiés en mesures du contrat. Aucun lot ne
doit lire un `0` legacy comme une mesure certaine.

---

## 3. Profils

### 3.1 Clé de profil

Un profil est la combinaison explicite :

```
(modèle_effectif, harnais, version_harnais, mode, rôle, compte, mode_de_compte)
```

* `mode` ∈ {`non-resident`, `resident`} (valeurs publiées ; le texte emploie
  aussi « non-résident » / « résident »). Le champ `mode` du registre
  (`execute`/`externe`) est un autre concept : il ne remplace pas celui-ci.
* `rôle` est une classe de politique, pas une identité d'agent : `pilot`,
  `review`, `audit`, `build`, `docs`, `watch`, `other` (la table §3.6 nomme
  `audit`). Le rôle effectif vient du canon et de la fiche de l'agent ; le
  profil ne le devine pas.
* `compte` et `mode_de_compte` (`subscription`/`api-key`) font partie de
  l'identité pour le cache et le coût ; ils ne changent pas la fenêtre du
  modèle, mais leur changement invalide la lecture de `Cost` et des caches.
  Depuis M4 (#6662), leur identité **non secrète** (nom de profil,
  identifiant de facturation, mode) est publiée dans le bloc additif
  `turn.context.adapter`, pas dans `profile` : le profil garde le modèle, le
  harnais, sa version, le mode, le rôle et `W`. Aucune clé, aucun chemin de
  fichier de clé, aucun secret n'entre dans l'un ou l'autre.

**Modèle effectif** : le modèle annoncé par le harnais pour le fil principal
(événement de session, `result`, `modelUsage`, `modelContextWindow`,
`config_option_update`). Le modèle *demandé* par le registre n'est qu'une
entrée ; s'il n'est pas confirmé, le profil porte `model_quality=requested`,
jamais `measured`. Un alias n'est résolu que par une table versionnée et
sans ambiguïté ; sinon `model_effectif=null`, `window=null`.

**Version du harnais** : version du binaire lue par
`harness_versions.probe` (`<binaire> --version`), enregistrée par hôte. La
version du descripteur (`1.0.0`, schéma 1) n'est pas la version du binaire et
ne doit pas la remplacer. Version illisible : `null` +
`version_unknown` dans `version_reasons` ; les `reasons` du profil restent
réservés au modèle et à `W`, pour que le corpus ne les attache pas à la
fenêtre.

### 3.2 Priorité et traçabilité des overrides

La précédence dépend de la clé ; elle est fixée par le code, pas par ce
document :

| Clé | Précédence (head 1.89.0) |
|---|---|
| `context_max_tokens` | politique déclarée par la fiche du canon (#7674 : `declared_policy.context_max_tokens`), sinon réglage explicite de l'agent, sinon défaut du harnais (`context_max_tokens_by_harness`, #6677 : deepseek 250 k ; #11123 : codex 100 k), sinon `AMEESH_CONTEXT_MAX_TOKENS` / défaut du paquet (15 M). `0` = plafond désactivé |
| `session_max_tokens` / `session.max_tokens`, `session.max_tokens_by_harness` | réglage explicite de l'agent (#5250), sinon canon compilé au commit appliqué (#4448), sinon `AMEESH_SESSION_MAX_TOKENS` (150 k). Pas de `0` extincteur documenté |
| `session_policy` | fiche du canon (#7674 : `session_policy`, `fresh_session: true` → `jamais`), sinon avatar `releve: preference` → `jamais` (#8204), sinon réglage de l'agent, sinon défaut de l'exécuteur |
| `turn_max_seconds`, `turn_mail_max`, `turn_grace_seconds` | réglage explicite de l'agent, sinon défaut de l'exécuteur ou de l'hôte |
| `turn_reread_budget` (CTX-04a) | réglage de l'agent, sinon rôle (`session.by_role`, #6046), sinon hôte (`AMEESH_TURN_REREAD_BUDGET`, défaut 0 = éteint) |
| `session_reread_budget` (CTX-04a) | réglage de l'agent, sinon hôte (`AMEESH_SESSION_REREAD_BUDGET`, défaut 0 = éteint) |
| `compact_tokens` (CTX-04c / #6040) | réglage de l'agent, sinon rôle (`session.by_role`, #6046), sinon aucun seuil passé : le harnais garde son défaut |
| `window_maintenance_share`, `window_input_reserve`, `window_output_reserve` (CTX-04b) | hôte/exécuteur seulement (`AMEESH_WINDOW_*`) ; part 0 = éteint, réserve négative = non déclarée |
| `resident`, `resident_sleep`, `resident_reread_max` | état local de l'hôte de l'agent, sinon défaut du paquet |

Tout override porte : portée, clé, valeur, **auteur**, **date**, **source**,
**raison**, valeur précédente, et profil(s) auxquels il s'applique. Un override
sans source ni date n'est pas traçable : il est refusé ou signalé, jamais
appliqué silencieusement.

**Source publiée.** `turn.context.policy.sources` publie la source des
réglages publiés : `turn_reread_budget` et `compact_tokens` (`agent`,
`role:<classe>`, `host` ou `default`, #6046), plus, depuis #9852 (r7),
`context_max_tokens`, `session_max_tokens`, `turn_max_seconds`,
`session_policy` et les deux réserves (`canon`, `canon:harness`, `agent`,
`harness:<nom>`, `host`, `default`). Une mesure attribue donc un effet à une
fiche, un rôle ou un hôte sans le déduire de la valeur.

Un override **ne survit pas** à un changement d'identité de profil s'il était
dérivé de l'ancien profil (fenêtre, seuil natif, marge, réserve). Il est
revalidé, conservé avec une nouvelle justification, ou retiré.

### 3.3 Revalidation à chaque bascule

Les événements suivants **invalident** `W`, la politique de compaction et les
composantes de `C_next` :

* changement de modèle effectif (y compris alias résolu différemment) ;
* changement de harnais ou de version de harnais ;
* passage non-résident ↔ résident ;
* changement de compte ou de mode de compte ;
* changement de rôle (et donc des réglages `session.by_role`, #6046) ;
* changement de politique déclarée par la fiche du canon ou de réglage de
  l'agent (`session_policy`, `context_max_tokens`, budgets, `compact_tokens`,
  part d'entretien) : les décisions sont revalidées, même si `W` ne change
  pas ;
* redémarrage du worker ou du harnais si la métadonnée n'est pas re-annoncée.

Après invalidation : `window=null` jusqu'à une nouvelle preuve runtime ; aucune
valeur de l'ancien profil n'est réutilisée, même si le nom du modèle est
identique. Une session peut continuer avec le nouveau profil, mais les mesures
`C_last`/`R_turn` redémarrent à la première mesure du nouveau profil et les
décisions de fenêtre attendent cette mesure.

### 3.4 Forme d'un profil (exemple de télémétrie)

```yaml
profile:
  schema: ameesh-context/1
  model_effective: claude-opus-5-5
  model_quality: measured
  harness: claude
  harness_version: 2.1.296
  harness_version_quality: measured
  version_reasons: []
  mode: non-resident
  mode_reasons: []
  role: build
  window_tokens: 1000000
  window_quality: measured
  window_source: runtime:modelUsage.contextWindow
  auxiliary_models: [claude-haiku-4-5]
  reasons: []
adapter:
  schema: ameesh-adapter/1
  harness: claude
  own_harness: claude
  borrowed: false
  version: 2.1.296
  version_quality: effective
  model:
    requested: claude-opus-5-5
    effective: claude-opus-5-5
    quality: effective
  effort:
    requested: high
    effective: null
    quality: requested
  account:
    name: claude-primaire
    billing_account: null
    credential_mode: subscription
    quality: requested
```

Ce n'est pas un fichier de configuration : c'est la forme que la télémétrie
publie, avec `null` et une raison quand une preuve manque. Les valeurs sont
illustratives ; un profil actif est daté et revalidé. Le bloc `profile`
(CTX-03b, #5146) porte le modèle effectif, le harnais et sa version, le mode,
le rôle et `W` ; le bloc additif `adapter` (M4, #6662) porte le réglage
réellement remis à l'adaptateur et l'identité non secrète du compte. Le seuil
natif de compaction n'est pas un champ de `profile` : la compaction **observée**
est dans `turn.context.compaction` (§4), et un seuil non établi reste nommé
inconnu (§7.4).

### 3.5 Combinaisons actives et capacités effectives (relevé 2026-12-05)

Les trois combinaisons ci-dessous sont celles du rejeu de la source et de la
plateforme au head. Les fenêtres sont des **métadonnées runtime observées**,
pas un catalogue ; elles doivent être revalidées à chaque démarrage. Les
versions de binaires sont relevées le 2026-12-05 et **diffèrent par hôte** :
Claude 2.1.296 sur `ameesh-agents-1`/`-3`, 2.1.328 sur `ameesh-agents-2`,
2.1.304 sur `pc-smichea` ; Codex 0.159.3 partout ; DeepSeek 0.2.1-rc.4 sur les
hôtes d'agents, 0.2.0-rc.2 sur `pc-smichea`. Le profil publie la version de
l'hôte du tour, jamais une version de catalogue.

| Id | Modèle effectif | Harnais / version | Mode | Rôles typiques | `W` observée | Source `W` | Compaction native | Contrôle Ameesh |
|---|---|---|---|---|---|---|---|---|
| P1 | `claude-opus-5-5` | Claude Code 2.1.296–2.1.328, `claude-stream-json` | non-résident | pilot, review, build | 1 000 000 | `modelUsage.contextWindow` (profil runtime) | oui, `--autocompact` (`auto` ou 100k–1M) ; seuil `auto` non établi | aucun appel `/compact` en non-résident ; plafond `context_max_tokens`, rotation dès 95 % du plafond (#7825) |
| P2 | `gpt-6.1-sol` | Codex CLI 0.159.3, `codex exec --json` / app-server | non-résident et résident | review, build, audit | 475 000 | métadonnée runtime du rejeu ; `W=null` sur `exec` sans annonce | oui au protocole (`thread/compact/start`, `model_auto_compact_token_limit`) ; seuil non établi ; l'opt-in `compact_tokens` (#6040) passe le seuil au lancement, Ameesh ne le demande pas en cours de tour | plafond par harnais 100 k par défaut (#11123), sur `C_last` ; entre deux tours seulement ; aucun contrôle en cours de tour |
| P3 | `deepseek-flash` | DeepSeek Harness 0.2.1-rc.4, `dsh` headless | non-résident | build, docs, watch | 1 000 000 | métadonnée runtime du rejeu ; non publiée par le chemin non résident | non établie ; aucun événement de compaction exposé | plafond par harnais 250 k par défaut (#6677), sur `C_last` ; pas de fenêtre, pas de compaction |

**Depuis CTX-03b (#5146), le profil du tour publie la fenêtre runtime** : un
tour non résident Claude lit `modelUsage` et résout le modèle **annoncé**
(jamais la première entrée, qui peut être un auxiliaire, R1) ; un tour résident
lit le profil du driver (`modelUsage`, `modelContextWindow`,
`usage_update.size`). Une fenêtre absente reste `null` avec `window_unknown` :
Codex `exec` sans annonce de fenêtre et dsh headless n'en donnent pas, et
aucune valeur du tableau n'est reprise par défaut. Les valeurs du tableau
restent des références qualifiées, pas un catalogue.

Le mode résident, **désactivé** au moment de la source (41 unités runner,
`resident off`), est couvert par les mêmes profils avec les capacités
suivantes ; il n'est pas activé par ce lot.

| Id | Profil résident | `W` | Compaction native / override Ameesh | Limite de contrôle |
|---|---|---|---|---|
| P1-R | Claude résident | `modelUsage.contextWindow` | natif + Ameesh `/compact` à 50 % de `W`, retry 600 s ; l'après vient de `compact_boundary` | la commande n'est pas une preuve ; rotation prioritaire |
| P2-R | Codex app-server résident | `modelContextWindow` | natif possible (`thread/compact/start`, `model_auto_compact_token_limit`) ; Ameesh ne le demande pas et ne lit pas `thread/compacted` | seuil natif inconnu ; rotation au plafond |
| P3-R | dsh ACP résident | `usage_update.size` | non établie ; le pont ACP n'expose pas de compaction | aucune demande possible ; rotation au plafond |

### 3.6 Rôles et politique

Le rôle ne crée pas de seuil : il sélectionne une politique et empêche de
réutiliser les valeurs d'un autre rôle.

| Rôle | Politique attendue | Session | Décision de fenêtre |
|---|---|---|---|
| `pilot` | longue session, rotation avec résumé (décision 0025 §3) | `taille` ou `par-lot` selon l'agent | compactage qualifié si `W` connue ; sinon plafond absolu |
| `review` | session fraîche par lot relu, gardée pour les re-freezes (0025 §2) | `par-lot` | plafond absolu ; compaction rarement utile |
| `audit` | session par mission d'audit, sans réutilisation d'un lot à l'autre | `par-lot` ou `taille` selon l'agent | plafond absolu ; compaction rarement utile |
| `build` | session fraîche par lot, gardée jusqu'à la fusion (0025 §1) | `par-lot` | plafond absolu ; compaction rarement utile |
| `docs` / `watch` | session courte par lot ou par passage | `par-lot` | plafond absolu |
| `other` | politique legacy, sans inférence | selon l'agent | aucune décision en pourcentage |

Le profil **complet** est le croisement d'une ligne 3.5 et d'un rôle 3.6. Une
valeur observée pour `pilot` ne vaut pas pour `review` ; une valeur observée en
non-résident ne vaut pas en résident.

**Rôle publié.** `turn.context.profile.role` porte la classe de politique,
jamais le nom de la fiche : le **premier** rôle déclaré dans `roles:` du canon
est le rôle principal, et les synonymes sont ramenés à cette classe
(`orchestrateur` → `pilot`, `relecture`/`qa` → `review`, `auditeur` → `audit`,
`implementation`/`composition` → `build`, `documentation`/`release-notes` →
`docs`, `github-watch`/`veille` → `watch`, le reste → `other`). Le mappage est
déterministe et versionné avec le code (`context_profile.ROLE_BY_CANON`) ; un
premier rôle hors vocabulaire, une fiche sans rôle ou un rôle illisible ne
devient jamais une supposition : il vaut `other` (le profil ne saute pas au
rôle suivant pour se fabriquer une politique).

---

## 4. Compactage natif

### 4.1 Politique par harnais

| Combinaison | Support | Seuil natif | Événements | Échec / incomplet | Override Ameesh | Limites du contrôle |
|---|---|---|---|---|---|---|
| Claude non-résident | oui (`--autocompact`) | `auto` par défaut ; valeur exacte **non établie** ; explicite 100k–1M si fourni | `system/compact_boundary`, `compact_metadata` avant/après | après absent : pas de mesure d'après ; aucun échec exploité par Ameesh | aucun en non-résident | Ameesh ne demande pas `/compact` ; il ne peut que tourner dès le seuil de rotation (95 % du plafond, #7825), sauf l'avant d'une compaction sans après (un tour de garde) |
| Claude résident | oui | natif `auto` + override Ameesh **50 % de `W`** (`COMPACT_SHARE`) | idem ; l'après met à jour `C_last` | pas d'après : garder l'avant, marquer `partial` ; retry 600 s borné ; pas de boucle ; rotation différée d'un tour au plus | `/compact` à 50 % ; retry 600 s | la commande n'est pas un succès ; la rotation gagne sur le compactage sur une mesure fraîche |
| Codex non-résident | oui au protocole | `model_auto_compact_token_limit` ; défaut **non établi** ; opt-in par agent `compact_tokens` (#6040) | item de rollout `compacted`, événement `context_compacted` ; lus par Ameesh (#6044) | après absent : `post` null, `C_last` garde l'avant, qualité `partial` | seuil passé au lancement (`-c`), sans demande en cours de tour | `codex exec --json` n'expose pas de contrôle en cours de tour ; le seuil est la seule prise ; plafond entre tours sinon |
| Codex résident | oui au protocole | idem ; **non établi** | `thread/compacted` (déprécié) et item `contextCompaction` ; lus par Ameesh (#6044) | après absent : `post` null, `partial` | aucun ; Ameesh ne lance pas `thread/compact/start` | fenêtre `modelContextWindow` mesurée, mais décision de compaction non pilotée |
| DeepSeek/dsh et ACP | non établi | non établi | aucun événement de compaction dans le pont ACP actuel | inconnu | aucun | seule la rotation au plafond est disponible |

### 4.2 Règles

* **Seuil natif non établi = pas de généralisation.** On ne suppose ni 50 %, ni
  un pourcentage de `W`, ni un seuil fixe. Le 50 % d'Ameesh en résident
  (`COMPACT_SHARE`, L81) est un **override Ameesh**, pas le seuil natif du
  harnais ; CTX-04b le remplace par sa part opt-in quand
  `window_maintenance_share` est déclarée.
* **Support n'est pas pilotage** : `resident_runner.NATIVE_COMPACT_HARNESSES`
  ne contient que `claude` au head. Codex résident sait compacter et Ameesh
  **lit** ses compactions (#6044), mais ne lui en demande pas ; le support du
  protocole n'autorise pas une demande automatique.
* **Une compaction demandée n'est pas une compaction réussie.** Seul
  `post_tokens` (ou la mesure du prochain appel) prouve l'effet. Sans après :
  `C_last` reste l'avant, qualité `partial`, et la prochaine mesure tranche.
* **La rotation gagne toujours** sur un compactage : si une mesure **fraîche**
  de `C_last` atteint le plafond dur, on clôture et on tourne ; on ne demande
  pas un compactage pour éviter une rotation due. L'avant d'une compaction
  sans après n'est pas frais : la rotation attend la mesure suivante, un tour
  au plus (garde bornée §6.2).
* **Pas de boucle** : après une demande, un délai de reprise (600 s en
  résident) empêche de redemander tant que le contexte n'est pas retombé.
* **Pas de compaction en cours de tour non résident** : Claude/DeepSeek/ACP
  peuvent seulement clôturer au point sûr ; Codex non-résident n'a aucune
  mesure par appel, donc aucune décision de compaction en cours de tour.
  #6040 : un seuil fixé avant le tour (`compact_tokens`) laisse Codex décider
  lui-même ; Ameesh ne décide rien en cours de tour.
* **Publication** : `turn.context.compaction` porte la compaction native
  observée du tour (`pre`, `post`, `quality`, `reasons`, `trigger`, `count`) ;
  le runner la publie pour un tour résident (le driver, `thread/compacted` ou
  l'item `contextCompaction`) comme non résident (`compact_boundary` du flux
  principal, ou item `compacted`/événement `context_compacted` du journal
  Codex). `pre` est le contexte de l'appel **immédiatement** avant, `post`
  celui de l'appel **immédiatement** après (jamais inventé ni emprunté plus
  loin : un appel illisible laisse `post` `null` et `partial`) ; `count` est
  le nombre de compactions observées dans le tour, et deux preuves de la même
  compaction ne comptent qu'une fois.
  `decision.compacted` vaut `true` quand elle est observée, `false` quand le
  tour n'a pas compacté — une compaction demandée par la politique n'est pas
  une réussite (§4.2). Le `false` explicite est ce qui permet au rejeu de
  juger la fenêtre ; `null` reste réservé au tour dont la mesure est perdue.

---

## 5. Table de décision

### 5.1 Priorité

1. **Garde de sécurité et d'autorité** : bail perdu, humain urgent,
   préemption, retrait d'hôte, pause opérateur, budget, batterie critique,
   plafond de durée, courrier borné. Aucune maintenance de contexte ne retarde
   ces gardes.
2. **Plafond dur de contexte** : `C_last >= context_max_tokens` → clôture au
   prochain point sûr, puis rotation avant le tour suivant. Entre deux tours,
   la rotation part du **plafond moins 5 %** (#7825) ; la clôture du tour en
   vol garde le plafond entier. La mesure de rotation survit au redémarrage de
   l'exécuteur (`last_turn_context`).
3. **Entretien de fenêtre qualifié** : `C_next`/`C_next_input` proche de `W`, avec
   fenêtre connue et compaction supportée → compactage ou renouvellement.
   CTX-04b l'implémente en opt-in (`window_maintenance_share`, défaut 0) et ne
   décide que si `W`, `C_last`, `O_last` et les réserves sont connus.
4. **Budget cumulé** : `R_turn`/`R_session` au-delà d'un budget configuré →
   clôture sûre, même session, sans rotation ni compactage pour ce seul motif.
   CTX-04a l'implémente en opt-in (`turn_reread_budget` /
   `session_reread_budget`, défaut 0) ; le mode legacy n'est pas changé.
5. **Frontière de lot / identité** : `par-lot`, lot fini, changement de
   modèle/compte/harnais/version/politique → session ou profil dédié,
   revalidation.
6. **Alertes et information** : `session_too_big`, `resident_reread_max`,
   `long_turn` ; elles informent, elles ne remplacent pas une décision.

### 5.2 Les quatre décisions

| Déclencheur | Mesure | Décision | Ne fait pas |
|---|---|---|---|
| **Budget cumulé** | `R_turn`, `R_session` | clôture sûre au point sûr, puis continuation sur la même session ; budget explicite et tracé | ne présente pas le budget comme un % de `W` ; ne tourne pas la session pour ce seul motif ; ne déclenche pas un compactage de fenêtre |
| **Occupation de fenêtre** | `C_last`, `C_next_input`, `C_next`, `W` | compactage natif qualifié si supporté et `C_next` proche de `W` (ou `C_next_input` proche de `W - O_reserve_next`) ; sinon rotation au plafond dur ; projection inconnue → aucune décision en pourcentage | n'utilise pas `R_turn`/`R_session` comme taille de fenêtre ; n'invente pas `W` |
| **Frontière de lot / identité** | lot du tour, profil | session dédiée `par-lot`, fermeture du lot fini, nouveau profil et revalidation à chaque bascule | ne réutilise pas une fenêtre, un seuil natif ou une marge de l'ancien profil |
| **Garde de sécurité** | bail, humain, hôte, budget, durée, courrier | traitement immédiat, prioritaire sur tout entretien | ne diffère jamais une garde pour « finir le contexte » |

Les lignes **budget cumulé** et **occupation de fenêtre** sont **implémentées**
par CTX-04a (#4970) et CTX-04b (#4971), mais **désactivées par défaut**
(budgets 0, part d'entretien 0, réserves non déclarées). Le mode legacy garde
exactement sa lecture, et les compteurs `session_max_tokens` /
`session_too_big` ne sont pas requalifiés en budget de tour. CTX-04b ne prend
aucune décision si `W`, `C_last`, `O_last`, la part ou les réserves manquent :
l'inconnue est publiée (`decision.window.unknowns`), jamais remplacée par zéro.

### 5.3 Compatibilité legacy : noms, mesures, valeurs

**Lecture rapide.** `context_max_tokens` est l'ancien nom d'un budget de
relecture (L60) devenu, depuis #2336, un plafond de **fenêtre** ;
`session_max_tokens` est la **garde historique de taille de session** (L11) ;
aucun des deux n'est un budget de relecture par tour. Le budget de relecture
par tour existe depuis CTX-04a (#4970) en opt-in (`turn_reread_budget`,
`session_reread_budget`, éteint par défaut) ; il ne se confond avec aucun des
deux noms legacy.

Ce lot ne change **aucune** valeur ni aucun comportement. Le tableau suivant
fixe la lecture exacte des noms existants au head `a897089de`.

| Nom legacy | Défaut / portée | Mesure réelle (head `a897089de`) | Cache | Décision | Nom cible (documentation) |
|---|---|---|---|---|---|
| `context_max_tokens` | 15 000 000 ; **fiche du canon (#7674) puis réglage de l'agent** puis défaut du harnais (`context_max_tokens_by_harness` : deepseek 250 000, #6677 ; codex 100 000, #11123) puis défaut global ; `0` = off ; vide = défaut du harnais puis défaut global | `C_last` : contexte du dernier appel du fil principal, cache lu et écrit compris ; repli sur les relectures du dernier tour inscrit au grand livre (`last_turn_reread`), **hors Codex** ; Codex sans relevé d'appel : pas de rotation sur la somme ; #7825 : rotation dès le plafond moins 5 %, mesure gardée au redémarrage | Claude : entrée + cache lu + cache écrit ; Codex : entrée ; DeepSeek/ACP : entrée + cache lu | clôture au point sûr au plafond ; rotation dès 95 % du plafond ; jamais un budget cumulé | `window.max_tokens` (plafond absolu de `C_last`) |
| `session_max_tokens` | 150 000 ; **réglage de l'agent (#5250)** puis canon `session.max_tokens` / `max_tokens_by_harness` (#4448) puis commun ; pas de `0` extincteur | `S_hist` = `sum(input_tokens + output_tokens)` des tours de la session ; Codex : dernier relevé cumulé du fil côté compteur vivant, somme des deltas côté grand livre ; reprise du grand livre au redémarrage | **hétérogène** : Claude/DeepSeek entrée non cachée ; Codex entrée cache inclus ; cache écrit exclu | rotation sur la taille (L11), au minimum de tours, jamais pendant un tour ; **sauf Codex depuis #10958** : le cumul ne rote plus, le contexte du dernier appel la juge (`context_rotation_due`) | `legacy.session_size_max` (garde de taille, pas fenêtre, pas coût) |
| `session_too_big` | même mesure et même seuil que `session_max_tokens` (#4448), réglage de l'agent compris (#5250) ; `--session-tokens`/`AMEESH_ALERT_SESSION_TOKENS` = surcharge globale | `S_hist` de la session courante, minimum de tours, aucun tour en cours ; silencieuse après rotation | idem `S_hist` | alerte seulement ; pour les harnais autres que Codex, la rotation est décidée par la même mesure dans `rotation_due` ; pour Codex, elle juge le contexte du dernier appel (#10958) | `legacy.session_size_alert` |
| `resident_reread_max` | 50 000 000 ; réglage local ; `0` = jamais | `R_session_L81` = somme des `turn_reread` résidents ; **inclut le cache écrit** ; distinct de `R_session` | Claude : entrée + cache lu + cache écrit ; autres : idem selon clés | alerte douce → rotation au moment calme (L81), pas une fenêtre | `reread.session_alert` |
| `context_max_tokens` (nom historique) | — | avant #2336 : somme des relectures du tour ; le nom est resté | — | **ne pas réutiliser cette lecture** : le code actuel mesure `C_last` | `window.max_tokens` ; l'ancien sens est retiré |

**Sémantique de `0` et du vide** :

* `context_max_tokens=0` : plafond désactivé (documenté), qu'il vienne de la
  fiche du canon (#7674) ou de l'agent ; vide = défaut du harnais (deepseek
  250 k, #6677 ; codex 100 k, #11123), sinon défaut global 15 M. Un `turn.context`
  publié par une version N-1, sans valeur par harnais, garde le défaut global
  qu'il a publié : le rejeu ne lui applique pas la valeur arrivée après lui.
* `session_max_tokens` : `0` n'est **pas** une extinction documentée ; le canon
  refuse `0` ; un réglage d'agent à `0` est traité comme vide et retombe sur le
  canon/global. Ne pas l'utiliser comme « off ».
* `resident_reread_max=0` : jamais de rotation sur le cumul résident.
* `session_policy=jamais` : aucune rotation L11/L60 ; les gardes de sécurité
  restent. Une fiche `fresh_session: true` implique `jamais` (#7674) ; un
  avatar `releve: preference` garde la session de son humain (#8204).
* `W=null` : inconnu, jamais `0` ; `C_next=null` si une composante manque ;
  `R_turn=null` si aucune mesure ; aucun `0` par défaut.

**Fenêtre de compatibilité** : les noms legacy restent acceptés et documentés
au moins jusqu'à une version majeure ultérieure. Les noms cibles sont des
alias de télémétrie ; aucune migration de configuration n'est faite ici.
CTX-02a/02b publient les deux jeux de champs en parallèle (les mesures
`ameesh-context/1` à côté du legacy) ; CTX-04a/04b ajoutent leurs modes
opt-in, mais le mode legacy garde exactement sa lecture.

### 5.4 Écarts documentaires constatés (hors périmètre de ce lot)

Ces écarts ne sont pas corrigés ici (une seule empreinte :
`docs/design/ctx-01-compteurs-contexte.md`) ; ils sont signalés pour un lot de
documentation distinct.

Les écarts de la révision 5 sont **clos au head** : `site/docs/reference/configuration.md`
décrit la mesure `C_last` (et non les relectures du tour), la convention de
cache et les budgets opt-in ; le commentaire de `src/ameesh/config.py` sur
`session_max_tokens` décrit `S_hist` et l'hétérogénéité du cache ; la section
correspondante de `docs/V1-MAILBOX-RUNNER.md` précise la convention par
harnais ; `src/ameesh/storage/postgres/costs.py::session_total` documente
exactement la somme `input_tokens + output_tokens` et l'inclusion du cache.
`session_too_big` garde son sens d'après #4448 (taille de session).

Écarts **restants** au head, hors empreinte :

* `site/docs/reference/configuration.md` et `docs/V1-MAILBOX-RUNNER.md` ne
  citent pas encore la précédence de la fiche du canon (#7674), la marge de
  rotation de 5 % (#7825) ni la surcharge d'agent `session_max_tokens`
  (#5250) ; ces trois faits changent la lecture d'un seuil.
* Les tableaux d'alertes qui citeraient l'ancien sens de `session_too_big`
  (relectures d'un tour) doivent être relus ; le code, lui, est aligné.

L'écart « sources partielles » de la révision 6 est fermé par #9852 (r7),
qui publie aussi `context_max_tokens`, `session_max_tokens`,
`turn_max_seconds`, `session_policy` et les réserves.

---

## 6. Cinq contre-exemples et cas limites

### 6.1 Les cinq reproductions de `replay_context.py`

`replay_context.py` est une annexe locale de l'étude du 2026-10-17, absente du
dépôt. Les cinq reproductions sont transcrites ici depuis la note de la
roadmap ; chaque ligne est rattachée à une exigence et à la vérification qui la
couvre. Le rejeu d'origine (Ameesh 1.11.4) et l'état du head 1.89.0 sont
séparés : le contrat ne prétend pas que l'ancien résultat est encore le
résultat actuel. Les cinq fixtures versionnées `tests/fixtures/ctx05/r1…r5` et
les tests `tests.test_ctx05a_corpus` / `tests.test_ctx05b_replay` ont été
exécutés le 2026-12-05 et sont verts.

| # | Reproduction | Résultat au rejeu d'origine | État au head 1.89.0 (vérifié le 2026-12-05) | Attendu cible | Exigence | Vérification |
|---|---|---|---|---|---|---|
| R1 | **Ordre des modèles dans `modelUsage`** : un modèle auxiliaire (200 k) précède le principal (1 M) | la fenêtre du principal peut être lue comme 200 k ; compactage/rotation au mauvais seuil | le profil CTX-03 résout le modèle **annoncé** et ignore l'auxiliaire ; le chemin de décision legacy `resident._on_result` prend encore la première entrée avec `contextWindow` (non requalifié par ce lot) | résoudre le modèle **principal effectif** ; si ambigu → `W=null` ; jamais la fenêtre auxiliaire pour le profil | EX-06, EX-07 | `test_4871_model_window`, `test_4892_model_window_hardening`, `test_5146_profile_publication`, fixture `r1_model_usage_order` |
| R2 | **Création du cache** : un premier appel Claude écrit 3 000 jetons de cache | le contexte est sous-estimé si l'écriture est omise ; le coût est mal ventilé si elle est confondue avec une relecture | `C_last` inclut l'écriture ; `R_turn` et `S_hist` ne l'incluent pas ; le grand livre la porte à part ; le normalisateur la nomme (`cache_write_tokens`) | `C_last` inclut l'écriture ; `R_turn` l'exclut ; `Cost` la porte séparément | EX-01, EX-03 | `test_4829_context_metrics`, fixture `r2_cache_creation` |
| R3 | **Granularité de remontée Codex** : dix appels de 60 k, un seul cumul de fin de tour | la somme des appels (600 k) est prise pour le contexte ; rotation à tort | `C_last`/`C_peak` Codex lus dans le journal (`last_token_usage`), pas la somme ; `S_hist` = dernier cumul côté compteur vivant, somme des deltas côté grand livre (#4448) ; `codex exec` sans relevé d'appel ne tourne pas sur la somme | une capacité par harnais : Codex non-résident ne décide pas en cours de tour ; jamais la somme comme `C_last` | EX-03, EX-05, EX-08 | `test_5148_codex_context_journal`, fixture `r3_codex_ten_calls` |
| R4 | **Priorité du budget cumulé sur le compactage** : 105 arrêts cumulés à 400 000, contexte médian 53 114 | le budget cumulé est lu comme une fenêtre ; arrêt/rotation alors que la fenêtre est loin d'être pleine | #2336 a séparé `context_max_tokens` (`C_last`) de la somme ; CTX-04a ajoute un budget de relecture **opt-in** qui clôt la même session sans tourner ni compacter ; le legacy n'actionne plus la fenêtre | budget cumulé → clôture sûre, même session ; fenêtre → compactage/renouvellement ; jamais un pourcentage | EX-02, EX-09 | `test_ctx04_budget_tour`, fixture `r4_cumulative_budget` |
| R5 | **Garde historique 150 000 et conventions de cache** : Claude et Codex comparés sur le même 150 k | le même nombre ne mesure pas la même chose ; Codex peut tourner au minimum de trois tours | `session_max_tokens` par harnais (#4448) avec surcharge d'agent (#5250) ; `S_hist` inclut le cache pour Codex, pas pour Claude/DeepSeek ; `session_too_big` = même mesure et même seuil | documenter la convention par harnais ; garder 150 k comme repli commun ; aucune comparaison brute entre harnais | EX-03, EX-10 | `test_4448_rotation_par_harnais`, fixture `r5_session_guard` |

### 6.2 Cas limites

| Cas | Comportement attendu | Exigence |
|---|---|---|
| **Modèle inconnu** | `W=null`, `window_quality=unknown` ; pas de pourcentage ni de compaction native ; plafond absolu de `C_last` et gardes legacy seulement ; aucune reprise du modèle précédent | EX-05, EX-07 |
| **Alias** | résolution explicite et versionnée seulement ; alias ambigu ou inconnu → `null` ; le modèle demandé n'est pas le modèle effectif | EX-06, EX-07 |
| **Bascule de modèle** | profil invalidé ; `W` et compactage revalidés ; `C_last`/`R_turn` repartent à la première mesure du nouveau profil ; la session peut continuer, sans valeur de l'ancien modèle | EX-06 |
| **Bascule de compte** | coût/cache revalidés ; `Cost` ne mélange pas forfait et API ; `W` seulement si le modèle et le harnais sont inchangés et la métadonnée re-annoncée | EX-06, EX-12 |
| **Bascule de harnais / version** | nouveau profil ; conventions d'usage et de cache changent ; aucune comparaison brute avec l'ancien ; session réouverte si le harnais/le compte/le dossier change (règle actuelle) | EX-03, EX-06 |
| **Cache inclus / exclu** | appliquer la table §2.2 ; jamais additionner `input` et `cached` pour Codex ; jamais comparer un total Claude à un total Codex | EX-03 |
| **Sous-agent** | mesuré à part ; exclu de `C_last`, `R_turn`, `R_session` du fil principal ; jamais un point sûr du tour principal | EX-04 |
| **Tour à plusieurs appels** | `O` est la sortie du tour, jamais celle du dernier appel ; `C_next` utilise seulement `O_last` ; si `O_last` n'est pas publié, projection `null`, pas de décision en pourcentage | EX-04, EX-05 |
| **Interruption avant résultat** | usage par appel s'il existe (`partial`) ; sinon `null` ; pas de `0` ; `O_last` du dernier appel s'il est publié, sinon projection `null` ; Codex sans relevé d'appel : pas de rotation sur la somme ; le tour de résumé raté devient le dernier tour mesuré | EX-04, EX-05 |
| **Compactage incomplet** | pas de `post_tokens` → garder l'avant, marquer `partial`, ne pas inventer l'après ; retry borné ; ni nouvelle demande ni rotation sur cet avant pendant le passage qui suit ; la mesure suivante tranche ; si un tour entier passe sans remesure, le plafond dur juge l'avant (garde bornée) | EX-08 |
| **Tour de résumé** | mesure `C_last` par appel si le flux en publie ; sinon repli `R_turn` du dernier tour, nommé `fallback`, **jamais** pour Codex | EX-05 |
| **Session reprise après redémarrage** | `S_hist` relu du grand livre ; `C_last`/`R_turn` non rechargés ; la mesure de rotation du contexte survit au redémarrage (#7825) ; la décision de fenêtre attend le tour suivant | EX-04, EX-05 |
| **Fenêtre absente** | `W=null` ; pas de compaction en pourcentage ; plafond absolu et rotation legacy seulement | EX-07 |
| **Fiche du canon / réglage d'agent** | la fiche l'emporte pour `context_max_tokens` et `session_policy` (#7674) ; l'agent l'emporte pour `session_max_tokens` (#5250) ; la source est publiée dans `policy.sources` depuis #9852 (r7) | EX-06, EX-10 |
| **Rotation à 95 %** | clôture du tour en vol au plafond entier ; rotation entre deux tours dès le plafond moins 5 % (#7825) ; `session_policy=jamais` désactive les deux | EX-09, EX-10 |
| **Bloc `adapter` absent** | événement antérieur à M4 : modèle/effort/compte restent `null` + `unknown`, sans backfill depuis le registre courant ; `profile` et `W` restent lisibles | EX-06 |
| **Budget de relecture opt-in** | `R_turn`/`R_session` au-delà du budget → clôture au point sûr, même session ; aucun effet sur `C_last`, `W` ou la rotation | EX-09, EX-12 |

### 6.3 Exigences et traçabilité

| Id | Exigence | Où |
|---|---|---|
| EX-01 | chaque grandeur a unité, périmètre, source, cache, remise à zéro, déduplication, absence | §2.1, §2.2 |
| EX-02 | `C_last`, `O_last`, `C_next_input`, `C_next`, `R_turn`, `R_session`, `O`, `D`, `Cost` sont distingués | §2, §5 |
| EX-03 | conventions de cache par harnais, sans comparaison brute | §2.2, §6.2 |
| EX-04 | déduplication : appel, blocs, cumuls, sous-agents, reprise | §2.1, §2.4, §6.2 |
| EX-05 | absence = `null` + raison ; repli nommé ; jamais `0` ni valeur supposée | §2.1, §6.2 |
| EX-06 | profil = modèle effectif + harnais/version + mode + rôle ; override traçable ; revalidation | §3 |
| EX-07 | fenêtre runtime, principale, jamais auxiliaire/précédente/catalogue par défaut | §3.1, §3.3, §6 |
| EX-08 | compaction native : support, seuil, événements, échec, contrôle, sans généralisation | §4 |
| EX-09 | table de décision : cumul → clôture ; fenêtre → entretien ; lot/identité → dédié ; sécurité → priorité | §5 |
| EX-10 | compatibilité legacy, `0`/vide, aucune valeur changée | §5.3 |
| EX-11 | les cinq reproductions et les cas limites sont rattachés à une exigence | §6 |
| EX-12 | coût de forfait ≠ facture API ; budget ≠ pourcentage de fenêtre | §2.1, §5.2, §6.2 |
| EX-13 | le contrat est revalidé au head ; chaque delta, chaque couverture et chaque inconnue est nommé | §10 |
| EX-14 | la source de chaque réglage qui décide est publiable et attribuable | §3.2, §10.4 |

---

## 7. Conformité, vérification et suite

### 7.1 Ce que ce lot livre

* ce contrat `ameesh-context/1` révisé 6 et ses profils ;
* la revalidation au head 1.89.0 : couverture des modules CTX-02 à CTX-06,
  deltas depuis la révision 5, tests exécutés (§10) ;
* les cinq reproductions rattachées à une exigence ;
* la lecture exacte des noms legacy et des valeurs `0`/vide, y compris la
  précédence de la fiche du canon et la marge de rotation ;
* une liste d'écarts documentaires et d'inconnues à corriger hors de cette
  empreinte.

### 7.2 Ce que ce lot ne fait pas

* aucun changement de `context_max_tokens`, `session_max_tokens`,
  `session_policy`, `resident_reread_max`, `turn_max_seconds` ;
* aucune migration, aucun nouveau champ de base, aucun nouveau réglage ;
* aucune activation du résident, aucun essai de modèle, aucun déploiement ;
* aucune décision sur les valeurs cibles (seuils natifs, part de compactage,
  réserves d'outils) : les modules CTX-04a/04b existent mais restent éteints
  par défaut, et toute activation appartient à l'owner.

### 7.3 Vérification attendue des lots suivants

La décision owner #244783 a (2026-12-05) a retenu **CTX-02** comme étape de
mesure ; #9852 (r7) l'instrumente. CTX-03 à CTX-06 sont livrés (modules et
tests, §10) et n'attendent qu'une décision d'activation.

* **CTX-02 (r7, #9852)** : comparer les grandeurs du contrat sur des tours
  réels, par harnais et par profil, avec `context_metrics`,
  `context_corpus`, `context_replay` et les compteurs legacy ; vérifier `W`
  publié, `model_quality`, `C_last`/`C_peak`/`O_last`, cache écrit, cumuls
  Codex, sous-agents et interruption. Le lot publie la provenance de tous les
  réglages et des réserves (§10.4), le cumul Codex du tour, la version de
  harnais, le drapeau partiel et les sous-agents au corpus ; mesure réelle,
  budget de performance et invariance dans
  [`ctx-02-mesures-contexte.md`](ctx-02-mesures-contexte.md). Observation
  seule, aucun seuil ni décision changés.
* **CTX-03** (déjà livré ; décision résidente requalifiée par #9920, r8) :
  `modelUsage` avec auxiliaire en premier — le profil **et** la décision
  résidente (`resident._on_result`, `_window` L81) retiennent la fenêtre du
  modèle principal effectif ; modèle absent ou ambigu → `W=null` avec motif,
  jamais la fenêtre d'un auxiliaire ou d'un modèle précédent ; une bascule de
  modèle invalide `_window` et le profil ; `post_tokens` absent → aucun après
  inventé et aucune nouvelle demande sur l'avant non remesuré ; une compaction
  rejouée ne compte qu'une fois ; bloc `adapter` absent.
* **CTX-04** (déjà livré, éteint) : budget de tour opt-in → clôture sûre sans
  rotation ; fenêtre connue → compactage/renouvellement ; budget legacy
  inchangé.
* **CTX-05** (déjà livré) : rejeu des 363 tours/105 arrêts, des cinq
  reproductions et des scénarios multi-tours ; décisions observées vs
  contrefactuelles séparées.
* **CTX-06** (déjà livré) : pilote orchestrateur, bilans 24 h/48 h, retour
  legacy.

### 7.4 Inconnues nommées (à ne pas combler par supposition)

* seuil natif exact de Claude `--autocompact auto` ;
* seuil natif exact de Codex `model_auto_compact_token_limit` et portée
  `total` / `body_after_prefix` ;
* politique native de DeepSeek/dsh et ACP (support, seuil, événements) ;
* réserves numériques par défaut de sortie, de consigne et d'outils pour
  `C_next` : les réglages existent (`window_input_reserve`,
  `window_output_reserve`), mais une réserve non déclarée (`< 0`) interdit la
  projection, elle ne vaut pas zéro ;
* table d'alias de modèles et de fenêtres, si elle est nécessaire ;
* valeurs cibles par rôle (CTX-04/CTX-06).

Deux inconnues de la révision 6 sont fermées par #9852 (r7) : la provenance des
réglages et des réserves est publiée (`policy.sources`, §10.4), et le corpus
recopie `profile.harness_version`. Les seuils natifs, la politique native de
compactage et les valeurs cibles restent, eux, inconnus.

Toute inconnue qui bloque une décision est nommée dans la télémétrie ; elle ne
devient jamais une valeur par défaut silencieuse.

### 7.5 Journal des versions

| Version | Date | Changement |
|---|---|---|
| `ameesh-context/1` r1 | 2026-10-29 | création : contrat, profils, décisions, cinq reproductions, compatibilité legacy |
| `ameesh-context-corpus/1` r1 | 2026-10-31 | corpus de rejeu CTX-05a (§8) |
| `ameesh-context/1` r2 | 2026-11-06 | #6040 : seuil de compaction native Codex par agent (`compact_tokens`, §4.1) ; `policy.compact_tokens` dans `turn.context` et le corpus |
| `ameesh-context/1` r3 | 2026-11-06 | #6044 : `C_peak` (pic d'entrée du tour) ; compactions Codex lues au journal (`compacted`, `context_compacted`) et au résident (`thread/compacted`, `contextCompaction`) ; `compaction.count` |
| `ameesh-context-corpus/1` r2 | 2026-11-06 | #6044 : `C_peak` (optionnel en lecture) et `decision.compaction.count` |
| `ameesh-context/1` r4 | 2026-11-09 | #6433 : `series` par étape (`steps`, `C_first`, `dC_max`, `dC_max_rank`) pour les harnais à usage par étape ; additif, optionnel en lecture |
| `ameesh-context-corpus/1` r3 | 2026-11-09 | #6433 : `series` optionnel, recopié du `turn.context` ; `not_published` sur un événement antérieur |
| `ameesh-context/1` r5 | 2026-11-15 | #7463/#7468 : bloc additif `counts` (tailles textuelles sans contenu, `steps`, `context_first_chars`) documenté au §2 et recopié au corpus (§8.1) ; `codex app-server` résident alimente le normalisateur ; `context_first_chars` reste mesuré pour un harnais hors des trois conventions |
| `ameesh-context-corpus/1` r4 | 2026-11-15 | #7463/#7468 : `counts` recopié sur liste blanche (compteurs entiers et noms d'outil bornés/filtrés), optionnel en lecture |
| `ameesh-context/1` r6 | 2026-12-05 | revalidation au head 1.89.0 : précédence de la fiche canon (#7674), surcharge d'agent `session_max_tokens` (#5250), marge de rotation de 5 % (#7825), profil publié CTX-03b (#5146) et bloc `adapter` (#6662) ; couverture, deltas et inconnues au §10. Aucune valeur ni aucun seuil changé |
| `ameesh-context/1` r7 | 2026-12-05 | #9852 (CTX-02) : `policy.contract_revision`, `turn_max_seconds`, réserves et `policy.sources` complets ; cumul Codex du tour (`usage_total`) pour `R_turn`/`O`/cache lu sans base cumulée ; observation seule, aucun seuil ni décision changés |
| `ameesh-context/1` r8 | 2026-12-06 | #9920 (CTX-03) : la décision résidente legacy (`_window`, L81) lit la fenêtre du modèle principal effectif — même preuve runtime que le profil — et l'invalide au changement de modèle ; une compaction sans `post_tokens` n'invente pas l'après et ne fonde ni nouvelle demande ni renouvellement avant la mesure suivante ; la rotation (résidente, legacy ou forcée) ne part pas sur l'avant et attend un tour au plus (garde bornée). Aucun seuil, aucune configuration, aucun mode résident changés |
| `ameesh-context/1` r9 | 2026-12-21 | #10958 : pour Codex, `S_hist` (`session_max_tokens`) ne déclenche plus la rotation ; la taille du contexte du dernier appel (`context_rotation_due`) et les garde-fous existants (forcée, compte, latence) la décident ; `session_too_big` garde `S_hist` |
| `ameesh-context/1` r10 | 2026-12-25 | #11123 : défaut du harnais `context_max_tokens_by_harness` pour Codex à 100 000 (rotation dès 95 000 avec la marge de 5 %), sur la mesure de 7 jours de l'étude 11123 ; même schéma, même mesure, même décision ; deepseek 250 k (#6677) et Claude 15 M inchangés |
| `ameesh-context-corpus/1` r5 | 2026-12-05 | #9852 : `harness_version`, `partial`, `subagents`, `policy.sources`/`contract_revision`/`turn_max_seconds`/réserves recopiés sur liste blanche ; optionnels en lecture, jamais `0` par défaut |

---

## 8. Corpus de rejeu — `ameesh-context-corpus/1`

CTX-05a (#5134) reconstruit un corpus de tours, **en lecture seule**, à partir
de deux sources : les événements `turn.context` publiés par CTX-02b (#4870) et
le grand livre `turn_costs`. Il alimente le rejeu contrefactuel de CTX-05b ;
il ne prend aucune décision et ne rejoue aucune politique.

### 8.1 Forme

Un fichier JSONL : une ligne par tour, schéma `ameesh-context-corpus/1`.
Chaque ligne ne porte que les clés de la liste blanche du module
`src/ameesh/context_corpus.py` ; une clé inconnue est refusée à la lecture
comme à l'écriture. Aucun prompt, résultat d'outil, texte de courrier, secret
ni chemin privé n'est recopié. Les mesures absentes restent `null` avec une
raison, jamais `0` (§2.4).

| Champ | Contenu |
|---|---|
| `schema` | `ameesh-context-corpus/1` |
| `turn_id`, `agent`, `started_ts`, `ended_ts`, `duration_s` | identité et fenêtre du tour ; `started_ts`/`ended_ts` viennent de la publication |
| `harness`, `harness_version`, `model`, `model_quality`, `mode`, `role` | profil effectif du tour ; `model_quality` vaut `measured` quand le flux a annoncé le modèle, `requested` quand seul le nom demandé au lancement est connu, `unknown` sans nom ; `harness_version` vient de `profile.harness_version` (#9852), `null` si le profil ne la publie pas |
| `session` | identifiant **opaque** : `sha256:` + 32 hex, lié à l'agent ; jamais l'identifiant brut |
| `session_seq` | rang du tour dans sa session (1..N), stable et suffisant au rejeu |
| `W` | fenêtre du modèle effectif : `value`, `quality`, `reasons`, `granularity`, `source` (provenance runtime) |
| `auxiliary_models` | modèles auxiliaires observés (jamais utilisés pour `W`) |
| `C_last`, `C_peak`, `O_last`, `C_next_input`, `C_next`, `R_turn`, `R_session`, `R_session_base`, `O`, `S_hist`, `cache_read_tokens`, `cache_write_tokens` | mesures au même format `{value, quality, reasons, granularity, source}` ; `C_peak` est le pic d'entrée du tour (#6044, absent `null` sur un événement antérieur) ; `R_session_base` est le cumul de relecture **avant** le tour |
| `series` | série par étape du fil principal (#6433) : `steps` (entier ou `null`), `C_first` et `dC_max` (mesures au même format), `dC_max_rank` (entier ≥ 2 ou `null`) ; **optionnel**, un corpus antérieur le laisse `null` avec `not_published` |
| `counts` | compteurs de tailles textuelles sans contenu (#7463, contrat r5) : `tool_calls`, `tool_output_chars`, `tool_output_max_chars`, `tool_output_chars_by_tool` (noms d'outil bornés et filtrés, `unknown`/`other`), `assistant_chars`, `steps`, `context_first_chars` ; chaque compteur absent reste `null`, jamais `0` (un harnais hors des trois conventions ne publie pas les tailles de flux, sauf `context_first_chars`) ; **optionnel**, un corpus antérieur le laisse `null` |
| `decision` | décision **observée** : `observed` ∈ `none`/`close`/`rotation`/`compaction`, `cause` normalisée, `compacted` (vrai si une compaction est publiée, `null` sinon), et les blocs `close`, `rotation`, `compaction`, `window` ; `compaction.observed`/`requested` séparent la réussite de la demande, `compaction.count` donne le nombre de compactions du tour (#6044) |
| `policy` | politique en vigueur au tour : `contract_revision`, `session`, `context_max_tokens`, `session_max_tokens`, `turn_max_seconds`, budgets opt-in, part d'entretien, seuil de compaction native `compact_tokens` (#6040), réserves `window_input_reserve`/`window_output_reserve` (une réserve non déclarée reste `< 0`, jamais `0`) et `sources` (provenance de chaque réglage : `canon`, `canon:harness`, `agent`, `harness:<nom>`, `host`, `default`) (#9852) |
| `partial` | drapeau du producteur : une mesure du tour est partielle (#9852) ; absent sur un événement antérieur, jamais `false` par défaut |
| `subagents` | mesures du fil des sous-agents, séparées du fil principal (#9852) : `calls`, `C_last`, `O_last`, `R_turn`, `O` et `cache.{read_tokens,write_tokens}` ; optionnel, `null` sur un événement antérieur |
| `legacy` | les onze compteurs legacy publiés à côté des mesures |
| `quality`, `reasons` | qualité d'ensemble (mesures principales) et raisons, triées |
| `source` | `event_id`, `observation_id`, `ledger_id`, schéma source, hôte |

Depuis CTX-03b (#5146), la publication `turn.context` porte le bloc `profile`
et le corpus en lit la fenêtre : `W` vient de `profile.window_tokens` avec sa
qualité et sa source ; à défaut, d'un `model_usage` brut résolu par
`context_profile.from_model_usage` (le modèle auxiliaire en première position
ne donne jamais `W`) ; à défaut, du `W` déjà utilisé par la décision, marqué
`fallback` avec `window_provenance_unknown`. Le nom du modèle et sa
provenance (`model_quality`) sont publiés : le nom annoncé par le flux est
`measured`, le seul nom du lancement reste `requested`. Un événement
antérieur, qui ne porte ni `profile` ni cette provenance, est traité comme
`requested` : une configuration n'est jamais requalifiée en mesure runtime.
Une fenêtre absente reste `null` avec `window_unknown` ; les fixtures R1 et R4
portent, elles, une fenêtre observée. `C_next_input`/`C_next` restent `null`
hors opt-in CTX-04b (`projection_not_published`). Aucune valeur n'est supposée
pour combler ces absences.

Depuis #9852 (contrat r7), le corpus recopie `profile.harness_version`,
`policy.sources`, `policy.contract_revision`, `policy.turn_max_seconds`, les
deux réserves, le drapeau `partial` et le bloc `subagents` sur liste blanche ;
un corpus antérieur les laisse `null` (ou `{}` pour `sources`). Une mesure par
version de binaire ou par provenance de réglage se lit donc directement dans
le corpus. Le cumul du tour lu au journal Codex (`usage_total`) alimente
`R_turn`/`O`/cache lu quand le flux n'a pas de point de départ cumulé, sans
jamais s'additionner à un total de flux ; `C_last`/`C_peak` restent au dernier
appel et au pic, et un cumul incomplet reste `partial`.

`S_hist` est reconstruit du grand livre : somme des `input_tokens +
output_tokens` des lignes `turn_costs` de la session jusqu'au tour inclus.
`R_session_base` suit la même lecture : somme des entrées relues (cache lu
compris, Codex entrée seule) des lignes **précédentes** ; sans ligne de grand
livre, il se déduit de `R_session - R_turn`, marqué `derived` ou `partial`. Un
`turn_id` sans ligne de grand livre reprend le `session_tokens` legacy de
l'événement, marqué `fallback` avec `ledger_row_missing` ; un écart entre les
deux marque `session_tokens_mismatch` et laisse la ligne `partial` — le grand
livre reste la mesure de référence, l'écart est nommé.

`C_next_input` et `C_next` ne sont publiés que si la décision de fenêtre les a
publiés (`decision.window`) ; sinon ils restent `null` avec
`projection_not_published`. Une compaction **demandée** n'est pas une
compaction réussie : `post_tokens` reste `null`, la raison
`post_tokens_unknown` le dit (§4.2). #6044 : `C_peak` est recopié de
`turn.context` quand il existe ; un événement antérieur le laisse `null` avec
`context_unknown`, jamais recopié de `C_last`. Le nombre de compactions
(`decision.compaction.count`) et le pic permettent de juger au rejeu le seuil
`compact_tokens` d'un agent sans confondre l'après-compaction avec le pic du
tour.

### 8.2 Export et bornes

```
ameesh context corpus export --out FILE [--days N | --since T] [--until T]
                             [--harness H] [--batch N] [--force]
ameesh context corpus check FILE
```

L'export est borné par la fenêtre d'insertion des événements et par le
harnais ; il lit le grand livre de chaque session une fois. Le corpus réel
n'est **pas** versionné dans le dépôt : l'écriture refuse un chemin dans un
arbre Git et pose le fichier en `0600`. Un événement hors schéma ou sans agent
est écarté avec sa raison, jamais transformé en ligne inventée.

### 8.3 Reproductions et vérification

Les cinq reproductions R1 à R5 de §6.1 sont versionnées dans
`tests/fixtures/ctx05/` et se relisent avec `read_corpus` : ordre de
`modelUsage` (R1), écriture de cache Claude (R2), dix appels Codex (R3),
400 k cumulés pour un `C_last` de 50 k et `W` de 1 M (R4), garde 150 k et
conventions de cache (R5). Les tests vérifient la liste blanche, l'absence en
`null` avec raison, la session opaque, l'écriture `0600` hors dépôt et
l'export borné.

Exécution du 2026-12-05, head `a897089de`, `PYTHONPATH=src python -m unittest` :
`test_ctx05a_corpus` et `test_ctx05b_replay` verts (avec
`test_ctx04_budget_tour` et `test_ctx04b_entretien_fenetre`) ; les cinq
fixtures se relisent et les décisions contrefactuelles restent séparées des
observées.

---

## Annexes

### A. Base factuelle datée

Source : plan `e18`, conversation
`conversation:smichea:2026-10-17:roadmap-gestion-contexte`.

* Ameesh 1.11.4 au moment de l'étude ; 41 unités runner actives, `resident
  off` ; 288 sessions échantillonnées. Le canon appliqué au 2026-10-29
  (`5a488730`) n'a pas de bloc `session` : les trois harnais retombent sur le
  seuil commun de 150 000.
* Rejeu fixe du 2026-10-16 02:19:40 au 2026-10-17 02:19:40 Europe/Paris :
  363 tours d'orchestrateur, 105 arrêts cumulés à 400 000 (plafond de l'agent
  observé, pas le défaut de 15 M), tous rapprochés des compteurs du flux.
* Sur les tours coupés, contexte d'entrée maximal par tour : médiane 53 114,
  maximum 93 714 ; fenêtre Claude principale annoncée 1 000 000. Ce ne sont pas
  des fenêtres pleines.
* Fenêtres observées : `gpt-6.1-sol` via Codex exec 475 000 ;
  `claude-opus-5-5` via Claude stream-json 1 000 000 ; `deepseek-flash` via dsh
  headless 1 000 000. Métadonnées runtime, pas catalogue universel.
* Cinq reproductions : ordre des modèles dans `modelUsage` ; création du cache ;
  granularité de remontée Codex ; priorité du budget cumulé sur le compactage ;
  garde historique 150 000 et conventions de cache différentes.

**Revalidation du 2026-12-05 (révision 6).**

* Head `a897089de` (release 1.89.0, coupure du 2026-12-05 10:01) ; canon
  appliqué `home @ 96217b9e9b11`.
* Modules livrés : `context_metrics.py` (CTX-02a), `context_profile.py`
  (CTX-03), `context_corpus.py` (CTX-05a), `context_replay.py` (CTX-05b),
  `context_pilot.py` (CTX-06) ; décisions CTX-04a/04b dans `runner.py` et
  `resident_runner.py`.
* Versions de harnais relevées par hôte : Claude 2.1.296 (agents-1/-3),
  2.1.328 (agents-2), 2.1.304 (pc-smichea) ; Codex 0.159.3 partout ;
  DeepSeek 0.2.1-rc.4 (hôtes d'agents), 0.2.0-rc.2 (pc-smichea).
* Tests ciblés exécutés : 165 tests (compteurs, profil, fenêtre, `counts`,
  `adapter`) puis 123 tests (corpus, rejeu, CTX-04a/04b), tous verts. Aucun
  seuil ni aucune configuration n'ont été modifiés.

### B. Références de code (head `a897089de`)

* `src/ameesh/adapters.py` : `usage_tokens`, `reread_tokens`,
  `context_tokens` ; `ClaudeStream`, `CodexStream`, `DshStream`, `AcpStream`.
* `src/ameesh/context_metrics.py` : `TurnNormalizer`, `CONVENTIONS`,
  `usage_fields`, `normalize_turn`, `MAX_CALLS` (CTX-02a).
* `src/ameesh/context_profile.py` : `from_model_usage`, `from_runtime_window`,
  `advance`, `publish`, `role_of`, `ROLE_BY_CANON`, `compaction`,
  `compaction_from_parts`, `adapter_snapshot`, `adapter_view` (CTX-03, M4).
* `src/ameesh/runner.py` : `AgentWorker.context_max_tokens`,
  `context_rotation_threshold`, `context_rotation_due`, `turn_close_due`,
  `reread_budget_due`, `_window_decision`, `_window_measure_keep`,
  `_publish_turn_context`, `_restore_last_context`.
* `src/ameesh/cost.py` : `TurnUsage`, `context_publication`,
  `CostBook.turn_usage`, `CostBook.record` ; `src/ameesh/storage/postgres/costs.py`
  : `session_total`, `session_reread` (#4448, CTX-02b).
* `src/ameesh/mechanics.py` : `Session`, `Document.session_max_tokens`,
  `mechanics.session_max_tokens`, `role_setting` (#4448, #6046).
* `src/ameesh/exploitation.py` : `declared_policy`, `effective_policy`,
  `effective_context_max`, `turn_reread_budget_source`,
  `compact_tokens_source`, `alerts`/`session_too_big`.
* `src/ameesh/resident_runner.py` : `turn_reread`, `maintenance`,
  `window_maintenance`, `NATIVE_COMPACT_HARNESSES`, `COMPACT_SHARE`,
  `COMPACT_RETRY_S`, `DEFAULT_REREAD_MAX`.
* `src/ameesh/resident.py` : `TurnResult`, `_on_result`, `_on_compact`,
  `_profile` (observation à côté de la décision legacy `_window`).
* `src/ameesh/context_corpus.py`, `context_replay.py`, `context_pilot.py`
  (CTX-05a/05b/06) ; `src/ameesh/harness_versions.py` : `probe`,
  `parse_version`.
* Tests : `tests/test_4829_context_metrics.py`,
  `tests/test_4870_context_publication.py`, `tests/test_4871_model_window.py`,
  `tests/test_4892_model_window_hardening.py`,
  `tests/test_5146_profile_publication.py`,
  `tests/test_5148_codex_context_journal.py`,
  `tests/test_6662_adapter_snapshot.py`, `tests/test_7463_context_counts.py`,
  `tests/test_7468_context_counts_contract.py`,
  `tests/test_ctx04_budget_tour.py`, `tests/test_ctx04b_entretien_fenetre.py`,
  `tests/test_ctx05a_corpus.py`, `tests/test_ctx05b_replay.py`,
  `tests/test_ctx06_pilote.py`, `tests/test_4448_rotation_par_harnais.py`,
  `tests/test_2932_rotation_codex.py`, `tests/test_l60_rotation_deepseek.py`,
  `tests/test_l81_resident_rotation.py`, `tests/test_l75_resident.py` ;
  fixtures `tests/fixtures/ctx05/r1…r5`.
* Docs : `docs/EXPLOITATION.md` (L60, L105, alertes),
  `docs/V1-MAILBOX-RUNNER.md`, décision 0025.

### C. Glossaire

* **appel** : une requête au modèle, identifiée par un `call_id` quand le
  harnais en publie un.
* **fil principal** : la conversation de l'agent ; les sous-agents en sont
  exclus pour les plafonds et les décisions de session.
* **fenêtre** : nombre maximal de jetons de contexte du modèle effectif.
* **occupation** : jetons réellement présents dans le contexte à un instant
  donné (`C_last`) ; **projection** : estimation pour le prochain appel
  (`C_next`).
* **relecture** : jetons d'entrée relus par un appel ou un tour, cache lu
  compris ; ce n'est pas l'occupation de la fenêtre.
* **rotation** : résumé dans l'ancienne session puis nouvelle session (L11).
* **renouvellement** : décision de rotation ou de compactage à une frontière
  de tour, selon la politique.

## 9. Rejeu contrefactuel — `ameesh-context-replay/1`

CTX-05b (#5135) rejoue un corpus §8 à travers les fonctions livrées
(`AgentWorker.reread_budget_due`, `resident_runner.window_maintenance`), sans
les recopier. Rien n'est activé : aucune écriture au registre ni au grand livre ;
le rapport s'écrit hors dépôt, en `0600`.

```
ameesh context replay --corpus FILE --candidates FILE --out FILE [--force]
```

Les réglages candidats sont une entrée, jamais une valeur du banc :
`{"candidates": [{"id", "match": {harness, model, role}, "settings": {…}}]}`, la
première entrée qui correspond s'applique. Réglages admis :
`turn_reread_budget`, `session_reread_budget`, `window_maintenance_share`,
`window_input_reserve`, `window_output_reserve`, `context_max_tokens`,
`session_max_tokens`, `session_min_turns`, `session_policy`. Un plafond ou la
politique absents reprennent la valeur observée au tour ; le reste absent demeure
éteint ou inconnu, et nommé.

Chaque tour porte `observed` (lu du corpus) et `counterfactual` (`decision`,
`cause`, `guard`, `reread`, `window`, `unknowns`), séparés ; `decision` à `null`
= pas de rejeu (aucun candidat, ou session divergente). La synthèse par profil
donne les écarts, les rotations évitées ou ajoutées (`unknown` : session non comparable, jamais comptée évitée), les inconnues et `judgeable`
(tours avec un `C_last`, tours où CTX-04b peut juger) ; rien n'est additionné entre
harnais. `decision.compacted` à `null` (non publié) vaut mesure inconnue pour la
projection. Les limites (mesures de fin de tour, divergence après
compaction ou rotation contrefactuelle, plafond de durée non rejoué) sont reprises
dans le rapport.

---

## 10. Revalidation au head 1.89.0 et couverture du plan e18

Cette section répond à la relance du 2026-12-05 : elle relit le code au head
`a897089de` (release 1.89.0), sépare ce qui était **déjà couvert** par les lots
antérieurs de ce qui a changé depuis la révision 5, et nomme les écarts qui
restent. Aucune valeur, aucun seuil ni aucune configuration n'a été modifié.

### 10.1 Couverture des exigences e18

| Exigence du plan e18 | Contrat | Code livré (lot) | Vérification | État |
|---|---|---|---|---|
| Contrat versionné des grandeurs, unité, périmètre, source, cache, remise à zéro, déduplication, absence | §2.1, §2.2, §2.4 | `context_metrics.py` (CTX-02a #4829) ; publication `turn.context` (CTX-02b #4870) | `test_4829_context_metrics`, `test_4870_context_publication` | couvert |
| Entrée du dernier appel vs occupation projetée, réserves de sortie, protocole/outils, marges du harnais | §2.3, §5.2 | `runner._window_decision` (CTX-04b #4971) ; `resident_runner.window_maintenance` | `test_ctx04b_entretien_fenetre` | couvert en opt-in ; réserves numériques non déclarées par défaut |
| Profils par modèle effectif + harnais/version + mode + rôle ; override traçable, revalidation à chaque bascule | §3 | `context_profile.py` (CTX-03 #4871/#5146) ; `adapter_snapshot` (M4 #6662) ; `exploitation.declared_policy` (#7674) | `test_4871_model_window`, `test_4892_model_window_hardening`, `test_5146_profile_publication`, `test_6662_adapter_snapshot` | couvert ; sources de réglages publiées (r7, §10.4) |
| Politique native de compactage et overrides : support, seuil/condition, événements avant/après, échec, délai, limites du contrôle | §4 | `context_profile.compaction*`, `runner` (journal Codex), `resident_runner.maintenance` ; #6040/#6044 | `test_5148_codex_context_journal`, `test_ctx04b_entretien_fenetre` | couvert ; seuils natifs inconnus (§7.4) |
| Table de décision : budget cumulé → clôture sûre ; fenêtre → compactage/renouvellement ; lot/identité → dédié ; sécurité prioritaire | §5.1, §5.2 | `runner.reread_budget_due` (CTX-04a #4970), `runner.turn_close_due`, `_window_decision` (CTX-04b) | `test_ctx04_budget_tour`, `test_ctx04b_entretien_fenetre` | couvert, opt-in éteint ; mode legacy inchangé |
| `context_max_tokens` vs `session_max_tokens=150000`, métriques différentes, convention cible sans changer les valeurs | §5.3 | `runner.context_max_tokens`/`session_max_tokens`, `mechanics`, `exploitation.alerts` | `test_4448_rotation_par_harnais`, `test_2932_rotation_codex`, `test_l60_rotation_deepseek` | couvert ; précédence et marge corrigées en §5.3 |
| Cinq reproductions de `replay_context.py` rattachées à une exigence | §6.1 | fixtures `tests/fixtures/ctx05/r1…r5` ; `context_corpus` | `test_ctx05a_corpus`, `test_ctx05b_replay` | couvert ; fixtures vertes le 2026-12-05 |
| Table de cas : modèle inconnu, alias, bascule modèle/compte/harnais, cache, sous-agent, interruption, compactage incomplet | §6.2 | `context_metrics`, `context_profile`, `context_corpus` | tests ci-dessus | couvert ; cas ajoutés pour la fiche canon, la marge de rotation et le bloc `adapter` |
| Spécification seulement, aucune application de configuration | §7.2 | — | — | respecté : aucun seuil, aucun réglage, aucune migration |

**Ce qui était déjà couvert avant ce lot.** Le contrat r5, les cinq fixtures,
les modules CTX-02a/02b, CTX-03, CTX-04a/04b, CTX-05a/05b et CTX-06, ainsi que
leurs tests, étaient déjà livrés. Ce lot n'a pas réécrit ces modules : il a
relu le code au head, corrigé les points où le contrat ne décrivait plus le
code (précédence, marge de rotation, profil publié, bloc `adapter`), vérifié
les cinq reproductions et exécuté les tests ciblés. Le travail restant de
CTX-02 est la **mesure** sur des tours réels, pas la spécification.

### 10.2 Deltas depuis la révision 5 (corrections intégrées)

| Delta | Avant (r5) | Au head 1.89.0 |
|---|---|---|
| Précédence de `context_max_tokens` | réglage de l'agent d'abord | fiche du canon (`declared_policy`, #7674) d'abord, puis agent, puis défaut du harnais, puis global |
| Précédence de `session_max_tokens` | « pas de réglage d'agent » | réglage de l'agent (#5250) d'abord, puis canon par harnais, puis 150 k |
| `session_policy` | réglage de l'agent, sinon exécuteur | fiche du canon (`fresh_session: true` → `jamais`), puis avatar `preference` → `jamais` (#8204), puis agent, puis exécuteur |
| Rotation de contexte | clôture au plafond, puis rotation | clôture au plafond ; rotation entre deux tours dès 95 % du plafond (#7825) ; mesure gardée au redémarrage (`LAST_CONTEXT_STATE`) |
| Profil `W` | publication CTX-02b sans profil ; `W=null` en réel | `turn.context.profile` (CTX-03b #5146) ; `W` peut être `measured` en non résident Claude et en résident ; sinon `null` + `window_unknown` |
| Décision résidente (L81) | première entrée de `modelUsage` (défaut R1 latent) | fenêtre du modèle principal effectif, même preuve que le profil (#9920, r8) ; compaction sans après non réutilisée |
| Identité de compte | dans la clé de profil, non publiée | bloc additif `turn.context.adapter` (M4 #6662) : nom, identifiant de facturation, mode ; aucun secret |
| Rôles | mapping dans `context_profile` | même mapping, source `roles.py` (#7792) ; premier rôle déclaré, sinon `other` |
| CTX-04/05/06 | « cible » ou non livré | modules livrés (`reread_budget_due`, `window_maintenance`, `context_corpus`, `context_replay`, `context_pilot`), éteints par défaut |
| Documentation | écarts site/config/V1 | clos au head ; restent la précédence et la marge ; source des réglages publiée (r7, §5.4, §10.4) |

### 10.3 Tests exécutés le 2026-12-05

Sur le worktree du lot, head `a897089de`, sans base de production :

```
PYTHONPATH=src python3 -m unittest -q \
  tests.test_4829_context_metrics tests.test_4871_model_window \
  tests.test_4892_model_window_hardening tests.test_5146_profile_publication \
  tests.test_5148_codex_context_journal tests.test_6662_adapter_snapshot \
  tests.test_7463_context_counts tests.test_7468_context_counts_contract
# 165 tests, OK (129,8 s)

PYTHONPATH=src python3 -m unittest -q \
  tests.test_ctx05a_corpus tests.test_ctx05b_replay \
  tests.test_ctx04_budget_tour tests.test_ctx04b_entretien_fenetre
# 123 tests, OK (153,6 s)
```

Les cinq fixtures R1–R5 sont lues et leurs assertions passent. Ce lot étant un
lot de **documentation/contrat**, il ne relance pas la suite complète (canon
§3 : doc seule, pas de CI) ; les tests ciblés ci-dessus couvrent les chemins
que le contrat décrit.

### 10.4 Écarts et inconnues à porter à CTX-02

1. **Sources de réglages — fermé par #9852 (r7).** `turn.context.policy.sources`
   porte désormais la provenance de `context_max_tokens`, `session_max_tokens`,
   `turn_max_seconds`, `session_policy`, des deux réserves, plus
   `turn_reread_budget` et `compact_tokens` (#6046). La précédence publiée suit
   la décision : `canon` / `canon:harness`, `agent`, `harness:<nom>`, `host`,
   `default` ; une mesure ne déduit jamais la source de la valeur.
2. **Profil et compaction native.** `profile` publie le modèle, le harnais, sa
   version, le mode, le rôle et `W` ; il ne publie pas la politique native de
   compactage (support, seuil, source). La compaction **observée** est dans
   `turn.context.compaction` ; le seuil natif reste inconnu. Si CTX-02 a besoin
   de la capacité déclarée par profil, elle doit être ajoutée comme champ
   additif et qualifiée, pas supposée.
3. **Corpus et version de harnais — fermé par #9852 (r7).** Le corpus recopie
   `harness_version`, `partial`, `subagents`, `policy.sources`,
   `policy.contract_revision`, `policy.turn_max_seconds` et les réserves sur
   liste blanche ; un corpus antérieur laisse ces clés `null` (ou `{}`).
4. **Réserves de fenêtre — fermé par #9852 (r7).** Les deux réserves sont
   publiées dans `turn.context.policy` et recopiées au corpus, une réserve non
   déclarée restant `< 0`. Un rejeu qui recalcule la projection les reçoit du
   tour observé quand le candidat les omet, et refuse la projection si elles
   manquent : jamais supposées zéro.
5. **Décision résidente legacy vs profil — fermé par #9920 (r8).** Le profil
   CTX-03 résolvait le modèle principal (R1), mais le chemin de décision
   résident legacy `resident._on_result` lisait la première entrée `modelUsage`
   pour `W`. #9920 fait lire à la décision résidente (`_window`, L81) la même
   preuve runtime que le profil : modèle principal **annoncé**, alias résolu
   seulement par une table versionnée, sinon `null` + motif ; une bascule de
   modèle invalide la fenêtre et le profil ; une compaction sans `post_tokens`
   laisse l'avant comme dernière mesure mais n'autorise ni nouvelle demande de
   compactage sur cet avant ni renouvellement, jusqu'à la mesure suivante. La
   rotation — maintenance résidente, plafond legacy à 95 % ou rotation forcée
   d'un tour clos — ne part pas non plus sur cet avant : elle attend la mesure
   du tour suivant ; si un tour entier passe sans remesure, le plafond dur
   juge l'avant comme seule mesure disponible (garde bornée). Aucun seuil,
   aucune configuration et aucun mode résident ne changent.
6. **Seuils natifs et alias.** Les seuils natifs Claude/Codex et la politique
   DeepSeek/ACP restent inconnus ; aucune table d'alias n'est activée par
   défaut (`NO_ALIASES`). Une fenêtre ou un seuil non prouvé reste `null`.

### 10.5 Re-estimation et suite

L'estimation initiale de 4 h supposait une spécification à écrire. Au head, le
contrat et les modules existent déjà : le travail de CTX-01 est une revalidation
ciblée, la correction des points de précédence/rotation/profil et la preuve par
tests ciblés. Le reste de la chaîne est la mesure CTX-02 (décision owner
#244783 a), puis les activations éventuelles de CTX-03 à CTX-06, chacune sous
décision owner. Aucun de ces travaux n'est lancé par ce document.
