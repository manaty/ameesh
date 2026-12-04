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
- Démontrer que les VM sont arrêtées une par une et que les autres peuvent servir la file. Les relevés GitHub de #8422 sont une pré-vérification, pas une preuve d'exclusion des prises locales.
- Préparer les entrées privées à partir des UUID et zone réellement relevés. Attention : une entrée ajoutée à `targets` dans un enrollment déjà activé est immédiatement active ; une simple entrée ajoutée ne constitue pas une inscription inactive. Valider le document et préserver les autres cibles ; activer uniquement après les avis et feu applicables.

## Points de conception ouverts — STOP avant pose et inscription

1. La preuve locale de `ci-runner-drain` gèle le cgroup puis cherche un processus Worker ou le marqueur de log d'un job. Il reste à démontrer le traitement d'une affectation déjà acceptée mais pas encore reflétée dans le log au moment du gel. Question transmise à mesh-design #243544 ; ne pas présenter cette preuve comme une garantie plus forte que celle démontrée.
2. Le worker actuel exécute `quiesce` sur deux ticks, borne les appels à dix secondes et ne dispose pas d'un rappel de reprise lorsque la preuve ultérieure échoue ou que le processus meurt. Le dispatch SSH forcé existant n'accepte pas la commande de drain CI. Une interface dédiée et une reprise autonome, bornée et exclusive du halt restent à concevoir et relire.
3. La sérialisation des trois cibles CI et l'absence de redémarrage des runners entre le dernier contrôle et le halt restent à démontrer sur le chemin effectif, y compris en cas de crash et de reprise.

## Validation attendue avant exécution

Tester les états runner libre, occupé, log absent ou illisible, cgroup et configuration non conformes ; refus, absence de signal au job occupé et reprise des seules unités arrêtées. Simuler échecs partiels, timeout, SSH coupé, arrêt du contrôleur à chaque étape, reprise concurrente au halt, relance et double exécution. Vérifier la limite de temps réelle, la sérialisation entre les trois cibles et les permissions par tentatives refusées. Tester la validation de l'enrollment sans révéler les secrets, puis le cycle sur une seule VM au feu prévu, avec observation des deux autres et vérification du retour en ligne de tous ses runners. Tout échec interrompt la procédure et appelle le retour documenté ; aucun cycle réel n'est inclus dans ce brouillon.
