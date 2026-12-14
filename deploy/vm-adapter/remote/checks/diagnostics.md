# Diagnostics des contrôles VM

Les argv de `enrollment.example.json` et de l’étape 6 du README restent
`/usr/bin/python3 -I /opt/ameesh-vm-adapter/checks/health.py` suivis de
`doctor` ou `version-mode`. Python peut être un lien root : chaque maillon
et chaque parent traversé doivent appartenir à root ; les répertoires et
la cible finale ne doivent être inscriptibles ni par le groupe ni par les
autres. Les bits de mode d’un lien sont ignorés, son propriétaire est vérifié.
Cela couvre aussi les liens intermédiaires de `/etc/alternatives`.

Le producteur publie ses échecs sous forme `étape:ClasseException` dans le
champ `reason` du reçu rouge et sur stderr, préfixé de `vm-health`.
Les étapes sont `setup`, `boot`, `verifier`, `inventory`, `runners-before`,
`venv`, `metadata`, `doctor`, `readiness`, `runners-after` et `publish`. La classe vient
d’une liste fixe ; une classe inconnue est ramenée à `Exception`. Aucun
texte d’exception, chemin privé, environnement ou DSN n’est ajouté au diagnostic.
Sur stderr seulement, un refus connu ajoute un motif fixe (#10452), par
exemple `vm-health runners-before:ValueError motif=old-venv` : `inactive`,
`daemon-reload`, `mode`, `old-venv`, `changed`, `lease`… (table `MOTIFS` de
`health.py`) ; un message inconnu n’ajoute rien, et la `reason` du reçu
garde la forme `étape:Classe`.
Le reçu vert conserve son schéma sans champ supplémentaire.

Un échec de lecture ou validation de la carte (`setup`) ne permet pas de
faire confiance à un chemin de reçu : seul stderr reçoit alors la raison.
Un échec d’écriture (`publish`) se signale aussi sur stderr ; le précédent
reçu expire selon les règles habituelles. L’unité utilisateur conserve
stdout à `null` et envoie stderr au journal. Pour consulter ces raisons,
sous le compte ameesh :

```sh
journalctl --user -u ameesh-vm-health.service -n 20 --no-pager
```

`version_mode` et `doctor` sont prouvés séparément (#6334) : un échec de
`doctor` ou de `readiness` laisse `version_mode` vrai si les exécuteurs et
le venv n’ont pas bougé pendant la sonde (`runners-after`) ; le reçu garde
alors `doctor` faux et sa raison. `readiness` lit une fois le registre
(`ameesh list --json`, dans la même unité transitoire que `doctor`) : chaque
exécuteur lancé, identifié par le `--runner-id` de sa ligne de commande
réelle (drop-ins compris), doit tenir un bail vivant, sans blocage d’hôte
(`hôte non prêt`, `base injoignable`, `dossier absent`). Un exécuteur qui
boucle au démarrage sans bail n’est donc plus vert. Aucun secret ni droit
supplémentaire : le même fichier d’environnement que `doctor`, sans sudo.

Retour prises fermées (#8069) : en `returning` prises fermées, seule la
sonde (`return_probe`) peut être réclamée (#7874) ; les autres exécuteurs
ne tiennent aucun bail. Quand un exécuteur lancé n’a pas de bail,
`readiness` lit alors le contrôle de l’hôte (`ameesh host status <hôte>`,
même unité transitoire ; l’hôte est celui des lignes du registre de ces
exécuteurs). En retour prises fermées, seul le bail de la sonde est exigé,
tenu par un des exécuteurs lancés ; les autres restent prouvés par
`runners-before` et `runners-after` (actifs, mode `execute`, venv). Dans
tout autre état, chaque exécuteur doit tenir son bail.

Inventaire (#8069) : les unités attendues sont lues du gestionnaire
utilisateur, plus d’une carte. Toute instance `ameesh-runner-agent@` que
`default.target` veut (`Wants=`, ses liens `.wants`, lus que l’instance soit
chargée ou non), et toute unité chargée qui est activée (`enabled`) ou non
`inactive` (active, `failed`, en redémarrage), est attendue et doit
tourner ; une unité désactivée et arrêtée
(agent retiré, essai fini) est ignorée. La clé `units` d’une ancienne carte
`health-producer.json` est obsolète et ignorée : ajouter ou retirer un agent
ne demande plus de pose root. Un exécuteur activé mais arrêté ou en échec
rend le reçu rouge (`runners-before:ValueError`).

Redémarrage (#10258) : un `systemctl restart` draine l’exécuteur
(`KillMode=mixed`, jusqu’à son `TimeoutStopSec`, 35 min sur les VM d’agents) ;
systemd montre alors `deactivating` (`stop-sigterm`), un court `inactive`,
puis `activating` avant que le lanceur ne soit vivant. Ces états transitoires
d’une unité attendue ne rendent plus le reçu rouge : l’exécuteur est écarté
de l’ensemble prouvé de cette lecture, les autres prouvent la version et le
mode. La tolérance est bornée : seul un `Result=success` est transitoire (un
bouclage de plantage montre `activating/auto-restart` avec `exit-code` ou
`signal`), systemd transforme un dépassement en `failed`, un `inactive` n’est
toléré que `RESTART_GAP_S` (30 s) après l’arrêt, et un rechargement systemd
en attente (`NeedDaemonReload`) refuse toujours. Une unité arrêtée ou en
échec stable, un bouclage de plantage et un mode `dry-run` stable rendent
toujours le reçu rouge. La readiness est relue sur les exécuteurs publiés
après la sonde, jamais sur l’instantané d’avant : un exécuteur revenu sans
bail, ou un processus remplacé pendant la sonde, n’est pas couvert par une
preuve antérieure. L’identité des processus publiés est revérifiée après
cette lecture ; s’ils changent encore, le reçu est rouge (`version_mode` et
`doctor`). Un exécuteur encore transitoire qui revient en mode `dry-run`
pendant cette lecture rend aussi le reçu rouge, même s’il n’est pas publié :
un mode faux actif n’est jamais couvert par la preuve des autres.

Déploiement (#10452) : `vm.sh installer` bascule `venv-courant` d’un coup,
puis `redemarrer` relance les exécuteurs un par un, chacun drainant son tour.
Jusqu’à son tour, un exécuteur tourne encore sur le venv précédent et le
vérificateur le refusait (`runners-before:ValueError`, 189 fois sur une VM
le 13/12 aux heures de staging). Un exécuteur en mode `execute`, lancé avant
la bascule, dont l’interpréteur vit dans un `venv-*` frère, lu au plus
`ROLLOUT_S` (2 h) après la bascule (date du lien `venv-courant`), est une
transition bornée : écarté de l’ensemble prouvé comme un redémarrage. Lancé
après la bascule sur l’ancien venv, au-delà de la borne, ou en `dry-run`, il
rend toujours le reçu rouge (`motif=old-venv`). Quand aucun exécuteur n’est
prouvé et que tous sont en transition bornée (redémarrage ou déploiement),
la lecture est non concluante : aucun reçu n’est écrit, le précédent expire
selon les règles habituelles (son `venv` n’est plus le vivant, donc
`version-mode` le refuse), stderr porte
`vm-health inconclusive <étape>:transition` et le code de sortie est 0.
À `runners-after`, ce cas n’est non concluant que si `doctor` était vert :
un échec de `doctor` suivi d’une vague où tous les exécuteurs redémarrent
publie le reçu rouge (`runners-after:ValueError motif=none-proven`), jamais
masqué par le reçu vert précédent.

Le lecteur SSH garde ses sorties supprimées. `version-mode` accepte un reçu
dont seul `doctor` est rouge (raison bornée présente) ; `doctor` refuse tout
reçu rouge.
Le producteur exécuté directement reste observable par son code de sortie
et son diagnostic stderr.
