# omartix-mirror

A gated copy of the Artix Linux x86_64 repositories (`system`, `world`,
`galaxy`, `lib32`) and the Armtix aarch64 repositories (`system`, `world`,
`galaxy`, `armtix`) for omartix, served from Cloudflare R2.

Artix mirrors occasionally publish a half-finished rebuild: on 2026-12-05
`libffi` 3.8.3 landed while `lib32-libffi` still required 3.8.2, and every
`pacman -Syu` failed. This mirror only moves forward when the new set of
databases is consistent.

## How it works

Every 4 hours (`.github/workflows/sync.yml`) `mirror.py sync` runs once per
architecture. Each has its own upstreams, snapshot and gate baseline, so a bad
push on one side holds only that side.

1. Downloads all four databases from one upstream mirror (Artix for x86_64,
   Armtix for aarch64).
2. **Per-package migration** (`migrate.py`): checks that every dependency of
   every package resolves, the way Debian moves packages from unstable to
   testing. Every package moves to its new version unless moving it leaves a
   dependency unsatisfied that the published snapshot satisfied. Then it and
   everything built from the same pkgbase stay at the published version
   (*held*), along with anything that must move with them. Example: protobuf
   bumps its soname and libphonenumber has not been rebuilt yet. protobuf and
   the packages already rebuilt against it stay at their published versions,
   and everything else moves. Once libphonenumber is rebuilt, the whole group
   moves in the next run. Upstream always carries a few dozen broken
   dependencies in obscure packages; those are carried as they are, so the
   rule is *no new breakage compared with the published snapshot*. With
   nothing held, upstream's databases are published byte for byte; otherwise
   the databases (`.db` and `.files`) are rebuilt from both sides. A group
   held longer than 2 days fails the run (`::error::`) after it publishes.
   `state/held.json` lists the held groups and why (`partial: true`).
3. Uploads every new package and signature, each verified against the
   sha256 and size in the database. x86_64 packages are signed by Artix and
   pacman checks those signatures, so the mirror cannot alter them.
   **Armtix signs nothing** (no package or database signatures; boxes use
   `SigLevel = Never` for its repos), so on aarch64 the sha256 check against
   upstream's database is the only check, and whoever can write to the bucket
   can change what aarch64 boxes install.
4. Only then replaces the live databases, and records the snapshot.

Weekly `gc` deletes packages that no recent snapshot needs.

## Use

```
Server = https://mirror.omartix.org/artix/$repo/os/$arch
```

The same line serves both architectures.

## Operate

Every command takes `--arch x86_64` (the default) or `--arch aarch64`; in CI
pick it with the `arch` input (scheduled runs do both). `accept` needs a single
architecture.

```
mirror.py status
mirror.py sync --dry-run            # gate + plan, uploads nothing
mirror.py sync --accept             # publish upstream as is, breakage and all (or bootstrap)
mirror.py rollback SNAPSHOT_ID      # live databases back to an earlier snapshot
mirror.py gc --dry-run
```

Needs `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_ENDPOINT` (repo secrets
in CI) and `pip install boto3`. Tests: `python -m unittest discover -s tests`. Bucket layout:

```
artix/<repo>/os/<arch>/           live databases + packages (what pacman reads)
state/current.json                x86_64: published snapshot, gate baseline
state/held.json                   x86_64: package groups held at the published version, and why
state/ties.json                   optional, by hand: [["sndio", "mpv", "ffmpeg"], ...] packages that only move together
state/snapshots/<id>/             x86_64: databases + state of each snapshot (rollback)
state/aarch64/...                 the same for aarch64
```
