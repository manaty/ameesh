# #9779 — préparation des VM CI pour l'adaptateur

**Brouillon de conception — aucune pose, inscription ou activation autorisée par ce document.** Exécution prévue par le bureau depuis BG après avis des familles requises et décision signée. Référence : dossier #9721 v4.2, branche `dossier/9721-ag2` ; les étapes propres aux agents et à la réplication ne s'appliquent pas aux VM CI.

## Périmètre et état relevé

Cibles : `ameesh-ci-1`, `ameesh-ci-2`, `ameesh-ci-3`, chacune `kind: ci`, sans sonde d'agent ni réplique. Le bureau rapporte le 04/12 : huit runners v2.338.2 par VM, exécutés sous `runner`, outil de drainage installé depuis 5e582c0e8, timer de cinq minutes, compte `vm-operator` absent. Relever à nouveau avant toute pose : identité des VM, adresses, UUID et zone privés, empreintes SSH, liste exacte des unités, version de l'adaptateur BG et état des runners. Disques à 81–87 % selon l'auditeur ; vérifier l'espace avant toute copie, ne pas ajouter de ménage à ce lot.

La clé root temporaire BG et la clé projet Scaleway ajoutées par le bureau sont à retirer après pose et vérification de l'accès opérateur, suivant le retour de la décision #243506. Conserver un accès de secours validé avant tout retrait ; la décision de pose doit explicitement couvrir les gestes concernés.

## Conditions avant toute inscription

- Une clé opérateur distincte par VM, vérification hors bande de son empreinte et de celle de l'hôte ; compte dédié sans shell utilisable, commande SSH forcée, droits et sudoers minimaux, contrôlés par `visudo` et par tests positifs et négatifs. Aucun accès root générique avec la clé opérateur.
- Installer et vérifier les pièces exactes relues, leur propriétaire et leurs permissions ; journal persistant, identité et état de démarrage vérifiés. Ne pas substituer les fichiers de l'AG2 : son endpoint suppose une base et une sonde agent absentes des VM CI.
- Vérifier sur chaque VM l'outil `ameesh-ci-runner-drain` à la version retenue de main, cgroup v2, les unités attendues et `Restart=no`. Toute preuve absente ou divergente interdit l'arrêt. Enregistrer avant drainage les unités actives ; la reprise ne doit démarrer que les unités arrêtées par ce drainage, puis vérifier leur écoute et leur présence en ligne.
- Le drainage doit refuser tout runner occupé et un état illisible. Le halt n'est possible qu'après un drainage réussi ; une annulation, erreur, expiration ou interruption du contrôleur doit assurer la reprise des unités arrêtées. La reprise et le halt doivent être exclusifs entre eux, y compris en cas de perte SSH et de redémarrage du contrôleur.
- Les relevés GitHub de #8422 sont une pré-vérification, pas une preuve d'exclusion des prises locales.
- Préparer les entrées privées à partir des UUID et zone réellement relevés. Attention : une entrée ajoutée à `targets` dans un enrollment déjà activé est immédiatement active ; une simple entrée ajoutée ne constitue pas une inscription inactive. Valider le document et préserver les autres cibles ; activer uniquement après les avis et feu applicables.

## Arbitrage mesh-design #243562 du 04/12 : modèle retenu

Le gel local ne prouve pas l'absence d'une affectation en transit. La garantie retenue borne ce risque : juste avant le drainage, lecture directe de l'API GitHub, aucun job queued ni in_progress dans le dépôt et tous les runners de la cible busy=false ; après l'arrêt des listeners et avant le halt, nouvelle lecture : tout job in_progress ou affecté à la cible impose l'abandon et la reprise immédiate. Au tick suivant le halt, un échec attribué à la perte d'un runner de cette VM déclenche une alerte nommée et un rerun. Un job perdu par panne d'infrastructure est non concluant, pas un défaut produit. Ces contrôles ne prouvent pas qu'aucun job accepté ne puisse être perdu.

Les trois VM peuvent être éteintes au repos. Une seule transition CI (quiesce vers halt, ou réveil) à la fois doit être assurée par le verrou de l'adaptateur ; ce n'est pas une exigence de garder deux VM allumées.

Le quiesce arme sur la VM un minuteur d'homme mort qui relance les seules unités arrêtées à son échéance si le halt ne s'est pas produit. Le halt désarme ce minuteur juste avant poweroff, dans le même script ; un échec de preuve appelle explicitement resume. Le dispatch SSH forcé expose les seules opérations ci-drain nécessaires (quiesce, resume, status, halt). Le test doit démontrer l'exclusion entre reprise et halt et l'absence de redémarrage entre la dernière preuve et le halt.

**STOP : ces mécanismes sont à implémenter et tester avant pose et inscription.** Le worker actuel borne les appels à dix secondes et répète quiesce sur deux ticks ; il ne possède ni lecture directe GitHub à ces étapes ni rappel de reprise à l'abandon. Le dispatch existant ne prend pas en charge les verbes CI. Le verrou worker actuel est transactionnel et propre à chaque hôte : il ne couvre pas une transition CI sur plusieurs ticks. La mort du script après désarmement du minuteur mais avant poweroff doit aussi provoquer une reprise autonome. Le service adaptateur ne déclare qu’un credential Scaleway ; les droits GitHub permettant les lectures et le rerun doivent être fournis et testés sans exposer de secret. La version installée de ci-runner-drain diffère de main : la reposer après validation, sans drainage préalable.

## Validation attendue avant exécution

Tester les états runner libre, occupé, log absent ou illisible, cgroup et configuration non conformes ; refus, absence de signal au job occupé et reprise des seules unités arrêtées. Simuler échecs partiels, timeout, SSH coupé, arrêt du contrôleur à chaque étape, reprise concurrente au halt, relance et double exécution. Vérifier la limite de temps réelle, la sérialisation entre les trois cibles et les permissions par tentatives refusées. Tester la validation de l'enrollment sans révéler les secrets, puis le cycle sur une seule VM au feu prévu, avec vérification du retour en ligne de tous ses runners. Tout échec interrompt la procédure et appelle le retour documenté ; aucun cycle réel n'est inclus dans ce brouillon.
