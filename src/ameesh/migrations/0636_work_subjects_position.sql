-- SPDX-License-Identifier: AGPL-3.0-only
-- 0636_work_subjects_position — #9790 (manaty/ameesh#7044, point 1).
--
-- Un planificateur externe (IMA) range les jalons de son backlog en sujets ;
-- un sujet n'avait pas d'ordre. `position` porte le rang de la phase dans son
-- projet, posé par `ameesh work subject add --order N` (idempotent : même
-- rang rejoué = inchangé). NULL = sans rang, rangé après les sujets ordonnés.
-- Pas d'unicité : deux phases parallèles peuvent partager un rang.
--
-- Additive et compatible N-1 : une colonne nullable que l'ancien code ne lit
-- ni n'écrit.

alter table work_subjects add column if not exists position integer;

-- ameesh: constraint not tightened
-- La colonne est neuve et nullable : les lignes existantes sont NULL et le
-- code d'avant ne l'écrit pas ; la contrainte ne refuse donc aucune ligne
-- existante ni aucune écriture N-1.
alter table work_subjects
    drop constraint if exists work_subjects_position_valid;
alter table work_subjects
    add constraint work_subjects_position_valid check (position is null or position >= 0);

comment on column work_subjects.position is
    '#9790 : rang de la phase dans son projet (work subject add --order), NULL sans rang';
