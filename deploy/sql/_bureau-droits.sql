-- SPDX-License-Identifier: AGPL-3.0-only
-- #6881 : la liste EXACTE des droits d'une connexion limitée du bureau, lue
-- par role-bureau.sql (pose) et _contrat-bureau.sql (audit). Une ligne par
-- relation et privilège ; `cols` NULL = toute la table (SELECT seulement),
-- sinon les seules colonnes nommées ; `opt_cols` : colonnes accordées en plus
-- si elles existent (ajoutées par un lot pas encore dans la base visée).
-- Ce que chaque droit sert (chemins tracés, #6881) :
--   lecture des lots exécutés (`work show`), liaison L41 (`mail bind`), prise
--   #6839 (`work claim`) et levée de SA réservation par l'exécutant réservé
--   (#7870, `work external-executor <lot> --clear`), reçus de provenance
--   (hooks), `agent-mail send|inbox|list` ; propositions de liens de projet
--   (#9768, `portfolio apply` : lecture du projet et du journal, ajout d'un
--   événement `proposed`, ou `verified` délégué avec approbation et
--   `delegated=true` #9898 ; la garde invoker vérifie l'acteur, l'hôte, la
--   délégation, la liaison L41 et la forme de l'approbation).
--   #7565 : `release catchup` lit les attestations via la vue barrière
--   ameesh_staging_attestations (staging.attested seulement), et les preuves
--   publiques des décisions approuvées déjà consommées via la vue barrière
--   ameesh_decision_proofs ; ni méta d'approbation, ni approbation en attente.
--   INSERT ameesh_events est borné par la garde : staging.catchup au nom du
--   bureau, objet/projet/hôte, schéma, SHA et résultat contrôlés ; SELECT(id)
--   sert au RETURNING. Depuis 0584, created_at est fixé par le serveur à
--   statement_timestamp(), même pour une date passée ou NULL ; une date
--   future reste refusée par la garde ameesh_events_dated.
--   #9896 : l'écriture d'une décision de projet déléguée (#9802) ajoute
--   l'INSERT borné sur roadmap_project_events (les colonnes de
--   `lifecycle_store.append`) et UPDATE(id) sur roadmap_projects, qui ne sert
--   qu'au verrou de ligne (`FOR UPDATE`) de la garde d'événement : aucun DML
--   réel n'est admis sur les définitions (zz_ameesh_limited_login, 0648), et
--   la garde 0642/0648 recalcule délégation, approbation et liaison L41.
-- Aucune table de secrets, de clés privées, d'approbation ou de comptes.
CREATE TEMP TABLE IF NOT EXISTS bureau_spec(rel text, priv text, cols text[], opt_cols text[]);
DELETE FROM pg_temp.bureau_spec;
INSERT INTO pg_temp.bureau_spec(rel, priv, cols) VALUES
  -- admission d'écriture et sonde de schéma (db.connect)
  ('schema_migrations','SELECT',NULL),
  ('schema_non_additive_migrations','SELECT',NULL),
  -- P1b #7650 : résolution du schéma physique des modules (`relation`,
  -- `schema_name`) ; noms et empreintes de schéma, aucun contenu d'agent,
  -- les mêmes colonnes que role-superviseur (#7649) — la sonde accepte les
  -- deux formes de droit depuis la revue B2 de #7650
  ('module_schemas','SELECT',ARRAY['module','schema_name','schema_sha256','created_at']),
  -- registre et noms (résolution, orthographe, réveil)
  ('agent_registry','SELECT',NULL),
  -- verrou de ligne seulement (FOR SHARE / FOR KEY SHARE) : toute écriture
  -- est refusée par ameesh_limited_login_guard (0567)
  ('agent_registry','UPDATE',ARRAY['updated_at']),
  ('agent_name_resolutions','INSERT',ARRAY['supplied_name','primary_name','operation']),
  ('agent_candidates','SELECT',NULL),
  -- #7058 : présence et non-lus (`agent-mail list`) ; la vue ne lit que
  -- agent_registry et agent_mailbox, déjà lisibles en entier
  ('agent_mesh_overview','SELECT',NULL),
  -- … et son prédicat de réclamation (canon_claim_predicate_sql) : les
  -- fonctions invocatrices ameesh_host_claims_open, ameesh_agent_claims_open
  -- et ameesh_handoff_fenced, aux seules colonnes qu'elles lisent
  ('host_lifecycle','SELECT',ARRAY['host','mode','claims_open','return_probe']),
  ('host_release_fences','SELECT',ARRAY['host','probe']),
  ('host_handoffs','SELECT',ARRAY['agent','fenced']),
  ('canon_state','SELECT',NULL),
  ('mesh_keys','SELECT',NULL),
  ('limited_logins','SELECT',NULL),
  -- liaison de session L41
  ('session_bindings','SELECT',NULL),
  ('session_bindings','INSERT',ARRAY['session_id','harness','host','agent','pid','pid_start','pid_started_at','created_by']),
  ('session_bindings','UPDATE',ARRAY['pid','pid_start','pid_started_at','revoked_at']),
  -- courrier
  ('agent_mailbox','SELECT',NULL),
  ('agent_mailbox','INSERT',ARRAY['sender','recipient','body','host','kind','payload','work_item_id','signature','signature_key','signed_payload','nonce','created_at','signature_expires_at']),
  -- `meta` : clé d'idempotence d'un envoi ; réservation (`meta.consigne`) et
  -- remise (`delivered_at`, `status`) du courrier reçu par le hook
  ('agent_mailbox','UPDATE',ARRAY['meta','delivered_at','status']),
  ('thread_index','SELECT',NULL),
  ('thread_index','INSERT',ARRAY['project','lot','transport','host','location','last_entry_id','last_mailbox_id','last_author','last_excerpt','last_at','entries']),
  ('thread_index','UPDATE',ARRAY['location','entries','last_entry_id','last_mailbox_id','last_author','last_excerpt','last_at','counted_until','updated_at']),
  -- #7565: filtered staging proofs; id alone supports INSERT RETURNING id.
  ('ameesh_staging_attestations','SELECT',NULL),
  -- Public signatures already consumed by a decision, never usable approvals.
  ('ameesh_decision_proofs','SELECT',NULL),
  -- Append-only public replacement evidence, required by owner authority gates.
  ('decision_supersessions','SELECT',NULL),
  ('ameesh_events','SELECT',ARRAY['id']),
  ('ameesh_events','INSERT',ARRAY['type','object','project','data','created_at']),
  -- lots (lecture), prise #6839 et levée de SA réservation par l'exécutant
  -- réservé (#7870) : la garde 0567 borne les lignes aux lots réservés à
  -- l'agent ; `external_executor` et `external_session` ne servent qu'à les
  -- effacer, jamais à réserver (la pose reste un geste de pilote).
  ('work_items','SELECT',NULL),
  ('work_items','UPDATE',ARRAY['external_executor','external_session','external_claim_session','external_claimed_at','external_claim_actor','external_claim_host','external_claim_proof','updated_at']),
  -- #9768 : propositions de liens de projet. La garde d'insertion (0637) est
  -- invoker : elle lit la définition du projet et la délégation, puis borne
  -- l'acteur à l'agent inscrit et la liaison L41 active. La connexion limitée
  -- n'a que SELECT sur roadmap_projects pour les liens (la sérialisation
  -- passe par un verrou consultatif) et l'ajout au journal ;
  -- `zz_ameesh_limited_login` (0637) y rejoue la garde de connexion limitée.
  -- #9896 : décision de projet déléguée (#9802). La lecture du journal sert au
  -- rejeu et au calcul de version ; l'INSERT est borné aux colonnes de
  -- `lifecycle_store.append` ; la garde d'événement (0642/0648) exige l'agent
  -- inscrit, sa délégation `delegates.dates`, l'approbation et la liaison L41.
  -- UPDATE(id) ne sert qu'au `FOR UPDATE` de cette garde (un verrou de ligne
  -- exige un droit UPDATE) ; `zz_ameesh_limited_login` (0648) refuse tout DML
  -- réel sur les définitions.
  ('roadmap_projects','SELECT',NULL),
  -- #11801 : l'écart de périmètre lit la définition d'une révision d'attache
  -- dans l'historique immuable (0624), pour `portfolio get|affected|gantt`
  -- et `ameesh work show`. Lecture seule, sans droit d'écriture.
  ('roadmap_project_revisions','SELECT',NULL),
  ('roadmap_projects','UPDATE',ARRAY['id']),
  ('roadmap_project_events','SELECT',NULL),
  ('roadmap_project_events','INSERT',ARRAY['project_id','version','decision_id','decision','before_value','after_value','binding_id']),
  ('roadmap_project_link_events','SELECT',NULL),
  ('roadmap_project_link_events','INSERT',NULL),
  ('work_item_events','SELECT',NULL),
  ('work_item_events','INSERT',ARRAY['work_item_id','state','note','actor','evidence']),
  ('work_item_milestones','SELECT',NULL),
  ('work_migration_reservations','SELECT',NULL),
  ('work_module_milestones','SELECT',NULL),
  ('work_item_estimates','SELECT',NULL),
  ('estimate_references','SELECT',NULL),
  ('work_resolutions','SELECT',NULL),
  ('work_packet_members','SELECT',NULL),
  ('work_packages','SELECT',NULL),
  ('merge_queue','SELECT',NULL),
  ('work_item_branch_heads','SELECT',NULL),
  ('work_item_measures','SELECT',NULL),
  ('work_item_dependencies','SELECT',NULL),
  ('work_item_delegations','SELECT',NULL),
  ('external_executors','SELECT',NULL),
  ('project_modules','SELECT',NULL),
  ('commitments','SELECT',NULL),
  ('work_landings','SELECT',NULL),
  -- gestes du portail des lots (résumé de progression de `work show`) : les
  -- colonnes de progress._ACTION_COLUMNS seulement ; ni args, ni empreinte,
  -- ni nonce, ni reçu. Les tables d'approbation (mesh_approvals,
  -- standing_approvals, reçus) restent fermées.
  ('actions','SELECT',ARRAY['action_id','project','work_item','proposed_by','connector','operation','target','class','state','attempts','last_actor','auth_kind','auth_approver','approvers','created_at','updated_at','approved_at','launched_at','finished_at']),
  ('turn_costs','SELECT',NULL),
  ('turn_resources','SELECT',NULL),
  ('spend_pending','SELECT',NULL),
  -- reçus de provenance (hooks)
  ('provenance_receipts','SELECT',NULL),
  ('provenance_receipts','INSERT',ARRAY['subject','sha','actor','session','turn','harness','work_item_id']),
  -- #6873 : le hook lit la révocation avant d'écrire (une preuve retirée ne
  -- redevient pas une preuve) ; lecture seule, le geste de révocation reste
  -- réservé au correcteur ou à l'owner.
  ('provenance_revocations','SELECT',NULL),
  -- séquences des INSERT ci-dessus (USAGE seulement)
  ('session_bindings_id_seq','USAGE',NULL),
  ('agent_mailbox_id_seq','USAGE',NULL),
  ('work_item_events_id_seq','USAGE',NULL),
  ('ameesh_events_id_seq','USAGE',NULL),
  ('agent_name_resolutions_id_seq','USAGE',NULL);
-- #6877 (0566) : le harnais et la ligne de liaison L41 de la prise, écrits
-- par claim/release dès que la migration est passée ; la garde 0567 les
-- contrôle
INSERT INTO pg_temp.bureau_spec VALUES
  ('work_items','UPDATE',ARRAY[]::text[],ARRAY['external_claim_harness','external_claim_binding']);
