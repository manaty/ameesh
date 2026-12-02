-- #9660 (manaty/ameesh#6891) : depuis quand le canon d'un hôte a son statut.
--
-- `checked_at` avance à chaque contrôle et `last_good_at` ne suit que
-- l'avance du commit audité : ni l'un ni l'autre ne dit depuis quand un
-- canon est `invalid`. L'alerte `host_canon_invalid` (passe notify
-- host-canon) a besoin de cet instant pour son délai de grâce : sans lui,
-- mac-ellietpk est resté 14 jours `invalid` sans que personne le sache.
--
-- La colonne est tenue au schéma, pour tous les écrivains (`record_state`,
-- `close_others`, `flag_default`, un écrivain resté sur la version
-- précédente) : le déclencheur la pose à l'insertion et à chaque changement
-- de statut ; une écriture qui ne la nomme pas la garde. Les lignes existantes partent de
-- l'application de la migration : aucune alerte avant le délai de grâce.
ALTER TABLE canon_state
    ADD COLUMN IF NOT EXISTS status_since timestamptz;

UPDATE canon_state SET status_since = now() WHERE status_since IS NULL;

COMMENT ON COLUMN canon_state.status_since IS
    '#9660 : instant du dernier changement de status (posé par déclencheur).';

-- ameesh: trigger compatible with previous code (il ne pose qu'une colonne
-- que le code précédent ignore, et ne change aucune autre valeur écrite).
create or replace function canon_state_track_status_since() returns trigger
language plpgsql as $$
begin
    if tg_op = 'INSERT' or new.status is distinct from old.status
            or new.status_since is null then
        new.status_since := now();
    end if;
    return new;
end $$;

drop trigger if exists canon_state_track_status_since on canon_state;
create trigger canon_state_track_status_since
before insert or update on canon_state
for each row
execute function canon_state_track_status_since();
