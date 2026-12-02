-- SPDX-License-Identifier: AGPL-3.0-only
-- 0620_guest_shell_protocol — #9585 (suite de #8553).
--
-- Le relevé publie, avec l'empreinte de la coquille invitée, le protocole
-- qu'elle parle (`SHELL_PROTOCOL`, lu dans le même fichier). Le drain n'exige
-- plus la coquille exacte de sa release : une coquille d'une release voisine
-- qui parle le protocole du bail (>= 2) est tolérée, ce qui évite de retarder
-- le retour d'un prêteur à 0 job pendant un déploiement échelonné. Une
-- coquille d'avant le bail (protocole absent ou < 2) continue de différer le
-- drain : elle peut lancer un job sans admission ni bail.
--
-- `guest_drain_requests.reason` porte le motif du drain différé, pour
-- `ameesh host status` ; chaque changement de motif est journalisé
-- (`host.drain_deferred`), jamais chaque tentative identique.
--
-- État de supervision seulement : aucun contenu de job, aucun secret. Le
-- superviseur peut lire `guest_shell_protocol` (un numéro, accordé dans
-- deploy/sql/role-superviseur.sql) ; `guest_drain_requests` reste fermée aux
-- deux rôles superviseur, comme en 0619.

alter table host_resources add column if not exists guest_shell_protocol integer;

comment on column host_resources.guest_shell_protocol is
    '#9585: protocol spoken by the installed guest shell (NULL none/unknown or runner too old); with guest_shell, lets a drain accept an N-1 shell that still enforces the lease.';

alter table guest_drain_requests add column if not exists reason text;

comment on column guest_drain_requests.reason is
    '#9585: why the last drain attempt was deferred (shown by `ameesh host status`); a change is journaled as host.drain_deferred.';
