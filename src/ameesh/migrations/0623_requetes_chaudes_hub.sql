-- SPDX-License-Identifier: AGPL-3.0-only
-- 0623_requetes_chaudes_hub — #9644 : les requêtes chaudes du hub lisent
-- leur index au lieu de recalculer ou de parcourir la table entière.
--
-- Constat (#5764, diagnostic bureau #241034 du 01/12 21:21Z) : sur le hub
-- manaty-mesh-1, le CPU est celui des backends postgres ; `pg_stat_statements`
-- désigne `work_item_events` par `work_item_id = ANY` (6,6 M appels, 88 ms),
-- l'agrégat `host_resource_daily` recalculé à chaque relevé (1,6 M appels,
-- 260 ms), `provider_balances` (5,1 M appels, 68 ms), la lecture des lots à
-- mesurer (60 k appels, 3,9 s) et `assignee … to_jsonb(work_items)` (25,4 M
-- appels, 11 ms). Les seq scans cumulés portent sur `host_resources`
-- (329 G tuples), `work_items` (153 G) et `provider_balances` (114 G).
--
-- Cette migration n'ajoute que des index (et une colonne de fraîcheur pour
-- l'agrégat journalier) : aucune donnée, aucune colonne existante modifiée.
-- Les constructions sont bornées (`lock_timeout`) : une migration qui ne
-- peut pas prendre son verrou échoue et reste en attente, elle ne fait pas
-- patienter chaque écrivain derrière elle. `provider_balances` (2,6 Mo),
-- `work_item_milestones` (35 Mo) et les index partiels de `work_items`
-- (quelques dizaines de lignes ouvertes) sont légers ; `work_item_events`
-- (167 Mo) n'est indexé qu'en partie, sur les notes de hold.
set local lock_timeout = '5s';

-- 1. ------------------------------------------- agrégat journalier borné
-- `sizing_history.refresh_host` recalcule les percentiles de la journée à
-- chaque relevé ; le relevé ne rafraîchit plus l'agrégat qu'une fois par
-- période (10 min), et la purge des journées n'a lieu qu'au changement de
-- jour. La colonne porte l'instant du dernier rafraîchissement, ou de la
-- finalisation d'une journée dont les relevés bruts sont incomplets ; les
-- écrivains N-1 l'ignorent et prennent le défaut, sans casser.
alter table host_resource_daily
    add column if not exists refreshed_at timestamptz not null default now();

-- 2. ------------------------------------------- lots ouverts (work_items)
-- Les lectures chaudes écrivent `state NOT IN ('delivered','promoted',
-- 'closed')` (la liste `_CLOSED` du cœur) : PostgreSQL ne peut pas en déduire
-- un parcours d'index et balaie les 8 190 lignes à chaque passe. L'index
-- partiel ne porte que les lots ouverts (une trentaine) ; le planificateur
-- le choisit pour la même expression `NOT IN` (vérifié sur copie : Bitmap
-- Index Scan sur `state NOT IN (...)`).
create index if not exists work_items_open_idx
    on work_items (id)
    where state not in ('delivered', 'promoted', 'closed');

-- 3. ------------------------------------------- dernières fusions (mesure)
-- `measure_candidates` partait de tous les lots démarrés (6 775 lignes)
-- pour n'en garder que les fusions récentes. L'index partiel donne les
-- jalons `merged` de la fenêtre directement.
create index if not exists work_item_milestones_merged_at_idx
    on work_item_milestones (at desc, work_item_id)
    where kind = 'merged';

-- 4. ------------------------------------------- soldes fournisseur
-- La série (provider, currency, account) est l'unité de lecture du dernier
-- solde : un index non partiel la donne dans l'ordre du temps. L'expression
-- `coalesce(account,'')` est celle que lisent déjà `balance_series` et
-- `recent_balance` (compte par défaut : NULL et '' sont la même série, et
-- l'index partiel 0028 ne couvre pas NULL). `provider_balances_observed_idx`
-- sert la fenêtre sans filtre de fournisseur (alertes, coûts) et la sonde
-- antérieure de `balances` ; `provider_balances_account_time_idx` sert
-- `recent_balance` (`provider`, compte, `observed_at > cutoff`).
create index if not exists provider_balances_series_idx
    on provider_balances (provider, currency, coalesce(account, ''),
                          observed_at desc, id desc);

create index if not exists provider_balances_observed_idx
    on provider_balances (observed_at desc, id desc);

create index if not exists provider_balances_account_time_idx
    on provider_balances (provider, coalesce(account, ''),
                          observed_at desc, id desc);

-- 5. ------------------------------------------- notes de hold du journal
-- `human_waits` lisait tous les événements des lots ouverts (3 400 lignes
-- pour 366 notes de hold) pour filtrer `btrim(note) ~* '^hold:'`. L'index
-- partiel ne porte que les notes qui commencent par hold/unhold (toute
-- ponctuation initiale admise : `[[:space:]]` de PostgreSQL ne couvre pas
-- tous les blancs de `HOLD_NOTE_WHITESPACE`, notamment NBSP et NEL ; la
-- classe large ne peut donc pas manquer une note retenue). La lecture
-- ciblée ajoute la même condition, sans changer son résultat.
create index if not exists work_item_events_hold_idx
    on work_item_events (work_item_id, id)
    where note ~* '^[^[:alnum:]]*(?:un)?hold';
