-- SPDX-License-Identifier: AGPL-3.0-only
-- 0646_work_subjects_major — #9836 (manaty/ameesh#7139), suite de #9742.
--
-- Le plancher majeur d'un sujet (décision owner #242966 a : « jamais en 1.x »)
-- vivait dans la configuration de l'hôte (`release.projects.<p>.major_subjects`).
-- La coupure de 10:00Z du 05/12 a tourné sur un hôte qui ne l'avait pas : 1.88.0
-- et 1.89.0 sont sorties en 1.x. Le plancher passe au registre, lu par tout hôte
-- qui peut tenir le bail de release : `major` est la majeure que le premier lot
-- du sujet ouvre (N.0.0), `major_lot` le lot où le go signé est demandé et lu.
-- Posés par `ameesh work subject major` ; NULL = sujet sans plancher.
--
-- Additive et compatible N-1 : deux colonnes nullables que l'ancien code ne
-- lit ni n'écrit.

alter table work_subjects add column if not exists major integer;
alter table work_subjects add column if not exists major_lot bigint;

-- ameesh: constraint not tightened
-- Les colonnes sont neuves et nullables : les lignes existantes sont NULL et
-- le code d'avant ne les écrit pas ; la contrainte ne refuse donc aucune ligne
-- existante ni aucune écriture N-1.
alter table work_subjects
    drop constraint if exists work_subjects_major_valid;
alter table work_subjects
    add constraint work_subjects_major_valid check (
        (major is null and major_lot is null)
        or (major is not null and major_lot is not null
            and major >= 1 and major_lot >= 1));

comment on column work_subjects.major is
    '#9836 : majeure ouverte par le premier lot du sujet (N.0.0), NULL sans plancher';
comment on column work_subjects.major_lot is
    '#9836 : lot où le go owner de la majeure est demandé et lu';
