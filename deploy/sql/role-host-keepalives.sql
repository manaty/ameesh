-- SPDX-License-Identifier: AGPL-3.0-only
-- rejeu-exempte: a bureau gesture, not a column contract: ALTER ROLE … SET tcp_keepalives_* on the host LOGIN roles needs ADMIN on each of them, which the migration owner lacks (no CREATEROLE); the bureau reruns it after each host admission (#10793).
-- #10793 : keepalives TCP côté serveur par défaut sur les rôles de connexion
-- des hôtes. Geste du BUREAU, hors migrations (L56) : un poste redémarré ou
-- suspendu ne ferme pas ses sockets ; avec les défauts (7200 s puis 9 × 75 s)
-- le serveur garde ses sessions ~2 h 10 et les compte dans `rolconnlimit`
-- (`too many connections for role`). Avec 60 + 6 × 10 s, une session morte
-- part en ~2 min, quel que soit le client (ameesh, psql, script).
--
--   psql "<DSN d'un rôle qui a ADMIN sur les rôles hôtes>" \
--        [-v group=ameesh_executor] [-v role=<rôle>] [-v apply=1] \
--        -f deploy/sql/role-host-keepalives.sql
--
-- Rôles visés (liste fixée par règle, jamais par nom) : les rôles LOGIN non
-- superutilisateurs, membres DIRECTS du groupe `group` (`ameesh_executor` par défaut : un rôle par hôte, voir
-- « Executor PostgreSQL role » dans docs/EXPLOITATION.md). #10805 : `-v role=`
-- ajoute UN rôle nommé par l'opérateur sur la ligne de commande (jamais dans
-- ce fichier), LOGIN non superutilisateur lui aussi : un rôle de connexion
-- partagé par plusieurs hôtes (« ameesh » sur un mesh pas encore passé aux
-- rôles par hôte), hors du groupe, que `ameesh doctor` signale. Un rôle peut
-- poser ses propres défauts sans ADMIN : sous ce rôle lui-même,
-- `-v role=<lui-même>` suffit (le groupe ne doit alors rien lister d'autre,
-- sinon le refus ADMIN annule tout ; `-v group=` vide pour l'éviter).
-- Sans `-v apply=1`,
-- le script LIT seulement : il liste chaque rôle avec ses réglages actuels.
-- Avec `-v apply=1`, une seule transaction pose les trois défauts sur chaque
-- rôle de la liste (ALTER ROLE … SET, niveau rôle, toutes bases) ; une erreur
-- (droit ADMIN manquant sur un rôle) annule tout. Une surcharge par base
-- (`ALTER ROLE … IN DATABASE … SET tcp_keepalives_*`) l'emporterait sur ces
-- défauts : la lecture les liste à part, et `apply` les RETIRE dans la même
-- transaction (`ALTER ROLE … IN DATABASE … RESET <réglage>`, pour chaque
-- réglage tcp_keepalives_* surchargé), le défaut du rôle s'applique alors
-- dans cette base aussi. Une surcharge de base seule (`ALTER DATABASE … SET`)
-- passe après le défaut du rôle : elle n'est pas touchée. Idempotent : le relancer
-- après chaque admission d'hôte couvre les rôles nouveaux. Les sessions
-- ouvertes ne changent pas : seules les sessions suivantes reçoivent ces
-- défauts. Vérification depuis chaque hôte : `ameesh doctor`, ligne
-- `keepalive  : role default 120s`.

\set ON_ERROR_STOP on
\if :{?group}
\else
  \set group ameesh_executor
\endif
\if :{?role}
\else
  \set role ''
\endif
\if :{?apply}
\else
  \set apply 0
\endif

SELECT r.rolname AS role,
       coalesce(nullif(array_to_string(ARRAY(
           SELECT c FROM unnest(s.setconfig) AS c
            WHERE c LIKE 'tcp\_keepalives\_%'), ', '), ''), '(défauts du serveur)')
         AS keepalives
  FROM pg_roles r
  LEFT JOIN pg_db_role_setting s ON s.setrole = r.oid AND s.setdatabase = 0
 WHERE r.rolcanlogin AND NOT r.rolsuper
   AND (r.rolname = :'role'
        OR EXISTS (SELECT 1 FROM pg_auth_members m
                     JOIN pg_roles g ON g.oid = m.roleid AND g.rolname = :'group'
                    WHERE m.member = r.oid))
 ORDER BY r.rolname;

-- surcharges par base, qui l'emporteraient sur le défaut du rôle
SELECT r.rolname AS role, d.datname AS database, c AS override
  FROM pg_roles r
  JOIN pg_db_role_setting s ON s.setrole = r.oid AND s.setdatabase <> 0
  JOIN pg_database d ON d.oid = s.setdatabase
 CROSS JOIN LATERAL unnest(s.setconfig) AS c
 WHERE r.rolcanlogin AND NOT r.rolsuper
   AND (r.rolname = :'role'
        OR EXISTS (SELECT 1 FROM pg_auth_members m
                     JOIN pg_roles g ON g.oid = m.roleid AND g.rolname = :'group'
                    WHERE m.member = r.oid)) AND c LIKE 'tcp\_keepalives\_%'
 ORDER BY r.rolname, d.datname, c;

\if :apply
BEGIN;
SELECT format('ALTER ROLE %I IN DATABASE %I RESET %s', r.rolname, d.datname,
              split_part(c, '=', 1))
  FROM pg_roles r
  JOIN pg_db_role_setting s ON s.setrole = r.oid AND s.setdatabase <> 0
  JOIN pg_database d ON d.oid = s.setdatabase
 CROSS JOIN LATERAL unnest(s.setconfig) AS c
 WHERE r.rolcanlogin AND NOT r.rolsuper
   AND (r.rolname = :'role'
        OR EXISTS (SELECT 1 FROM pg_auth_members m
                     JOIN pg_roles g ON g.oid = m.roleid AND g.rolname = :'group'
                    WHERE m.member = r.oid)) AND c LIKE 'tcp\_keepalives\_%'
 ORDER BY r.rolname, d.datname, c
\gexec
SELECT format('ALTER ROLE %I SET %s = %s', r.rolname, k.name, k.value)
  FROM pg_roles r
 CROSS JOIN (VALUES ('tcp_keepalives_idle', 60),
                    ('tcp_keepalives_interval', 10),
                    ('tcp_keepalives_count', 6)) AS k(name, value)
 WHERE r.rolcanlogin AND NOT r.rolsuper
   AND (r.rolname = :'role'
        OR EXISTS (SELECT 1 FROM pg_auth_members m
                     JOIN pg_roles g ON g.oid = m.roleid AND g.rolname = :'group'
                    WHERE m.member = r.oid))
 ORDER BY r.rolname, k.name
\gexec
COMMIT;
\endif
