# omartix-mirror

A gated copy of the Artix Linux x86_64 repositories (`system`, `world`,
`galaxy`, `lib32`) for omartix, served from Cloudflare R2.

Artix mirrors occasionally publish a half-finished rebuild: on 2026-12-05
`libffi` 3.8.3 landed while `lib32-libffi` still required 3.8.2, and every
`pacman -Syu` failed. This mirror only moves forward when the new set of
databases is consistent.

## How it works

Every 4 hours (`.github/workflows/sync.yml`) `mirror.py sync`:

1. Downloads all four databases from one upstream Artix mirror.
2. **Gate:** checks that every dependency of every package resolves within
   that set. Upstream always carries a few dozen broken dependencies in
   obscure packages, so the rule is *no new breakage compared with the
   published snapshot*. If there is, the run is held (a warning; an error
   after 2 days) and the published snapshot stays.
3. Uploads every new package and signature, each verified against the
   sha256 and size in the database. Packages are signed by Artix and pacman
   checks those signatures, so the mirror cannot alter them.
4. Only then replaces the live databases, and records the snapshot.

Weekly `gc` deletes packages that no recent snapshot needs.

## Use

```
Server = https://mirror.omartix.org/artix/$repo/os/$arch
```

## Operate

```
mirror.py status
mirror.py sync --dry-run            # gate + plan, uploads nothing
mirror.py sync --accept             # publish despite new breakage (or bootstrap)
mirror.py rollback SNAPSHOT_ID      # live databases back to an earlier snapshot
mirror.py gc --dry-run
```

Needs `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_ENDPOINT` (repo secrets
in CI) and `pip install boto3`. Bucket layout:

```
artix/<repo>/os/x86_64/           live databases + packages (what pacman reads)
state/current.json                published snapshot, gate baseline
state/held.json                   why the last run was held, if it was
state/snapshots/<id>/             databases + state of each snapshot (rollback)
```
