-- SPDX-License-Identifier: AGPL-3.0-only
-- 0639_app_alerts_canon_snapshot — #9789 (manaty/ameesh#7042).
--
-- Un livreur sans canon sur disque ne savait résoudre ni les canaux d'une
-- route d'application (`alerts.routes` de la fiche Application) ni l'avatar
-- de l'humain destinataire : ces alertes attendaient sans être livrées.
-- L'application qui lève lit déjà le canon (la fiche valide la levée) ; la
-- ligne en garde désormais ce qu'elle y a lu :
--   route_channels  canaux de la route au moment de la levée (route seule)
--   avatar          avatar de l'humain au canon de la levée (`--to` seul)
--   snapshot_episode  l'épisode pour lequel ces deux valeurs ont été lues
-- Le livreur préfère son propre canon et ne prend l'avatar de la ligne que
-- si le registre dit cet agent admis et responsable de CET humain.
--
-- Additive et compatible N-1 : colonnes nullables, aucun backfill ; l'ancien
-- code n'écrit pas ces colonnes et ne les lit pas. Un écrivain N-1 qui
-- rouvre une alerte résolue (épisode + 1, peut-être vers une autre route ou
-- un autre humain) laisse l'instantané de l'épisode précédent : le lecteur
-- n'en tient compte que si `snapshot_episode = episode` (avis #50707).

alter table app_alerts add column if not exists route_channels text[];
alter table app_alerts add column if not exists avatar text;
alter table app_alerts add column if not exists snapshot_episode bigint;

comment on column app_alerts.route_channels is
    '#9789 : canaux de la route lus au canon de la levée (NULL : humain ou levée N-1)';
comment on column app_alerts.avatar is
    '#9789 : avatar de l''humain lu au canon de la levée (NULL : aucun, route ou levée N-1)';
comment on column app_alerts.snapshot_episode is
    '#9789 : épisode de route_channels/avatar ; ignorés quand il diffère de episode (réouverture N-1)';
