# Restored database witness

An installed external consumer of `Fixture.attach` in `ameesh.public.fixture`
([#10234](https://github.com/manaty/ameesh/issues/7334)). A consumer rehearsing
an upgrade restores a backup into a disposable PostgreSQL database it owns and
runs its smoke tests on that exact schema; the fixture attaches it without
creating, migrating or dropping anything. This directory is its own
distribution, outside `src/`: it imports only `ameesh.public.fixture`,
`ameesh.public.mail` and the Python standard library.

## What it proves

The witness plays two parts.

The **operator** uses its own SQL client (`psql`) on its own database: it
creates `rehearsal_<random>`, restores the released schema into the non-public
schema `rehearsal` (`ameesh migrate` stands in for `pg_restore` here), writes a
marker table, later records a non-additive migration this release does not
know (as a backup of a newer release would carry), and drops the database at
the end. That SQL targets the consumer's database only, never through the
fixture.

The **smoke** uses the published surfaces only:

- `Fixture.attach(dsn, schema="rehearsal")` reports the inventory
  (`ATTACH_SCHEMA`), selects the schema in the child environment, carries no
  admin DSN, and the marker is visible;
- with a consumer canon and a fake harness written under the fixture root (no
  real model), one bounded runner pass (`--once --wait`) holds a lease on the
  restored schema and delivers a mail whose receipt came from
  `ameesh.public.mail`;
- `close()` removes the private root; the database, the schema and the marker
  are still there;
- an invalid or absent schema is refused with code `refused`;
- on the incompatible inventory the attachment still succeeds and the
  installed writer refuses (`writes refused`): compatibility is the write
  admission's decision, not the fixture's.

The synthetic rows the smoke wrote (agents, canon state, mail, lease, turn)
stay in the consumer's database until the operator drops it.

It prints one JSON report and exits 0 only if every check passed.

## Run it

```sh
export AMEESH_FIXTURE_ADMIN_DSN='postgresql://role@127.0.0.1:5432/postgres'
python restored_witness.py
```

The role needs `CREATEDB` here only because the witness is its own operator;
`Fixture.attach` itself needs a role that can connect and write what the smoke
exercises. `psql` must be on `PATH`. `tests/test_10234_fixture_attach.py`
runs this witness with `AMEESH_TEST_DSN` and checks the report and the
operator's drop.
