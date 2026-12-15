#!/usr/bin/env python3
"""omartix-mirror: a gated copy of Artix x86_64 and Armtix aarch64 on Cloudflare R2.

    mirror.py [--arch A] sync [--dry-run] [--accept] [--prefix P] [--max-new N]
    mirror.py [--arch A] gc [--keep 3] [--grace-days 7] [--dry-run]
    mirror.py [--arch A] rollback SNAPSHOT_ID
    mirror.py [--arch A] status
    mirror.py [--arch A] regate BASE_SNAPSHOT [--dry-run]

Each architecture is mirrored on its own (ARCHES below): its own upstreams,
repos, published snapshot and gate baseline, so a broken Armtix push holds
only aarch64 and a broken Artix push only x86_64. x86_64 keeps its state at
state/ (where it started); other architectures use state/<arch>/.

sync:
  1. Fetch the repo databases (x86_64: system world galaxy lib32; aarch64:
     system world galaxy armtix) from the first upstream mirror that serves
     all of them, so they are one consistent set.
  2. MIGRATE (migrate.py): every package moves to the new version unless that
     leaves a dependency unsatisfied that the published snapshot satisfied;
     those (and what must move with them) stay at the published version.
     Upstream's long-standing breakage is carried as it is. Nothing held:
     upstream's databases are published verbatim; otherwise rebuilt from both.
  3. Upload every package (and .sig) the candidate lists that R2 lacks, each
     checked against the sha256 and size in the database.
  4. Only then publish the databases: a copy under <state>/snapshots/<id>/ and
     the live ones that pacman reads, plus <state>/current.json.

Packages live once, beside the live databases, so pacman's ordinary
Server = https://<host>/artix/$repo/os/$arch works. Old packages stay until gc
finds them unreferenced by the last --keep snapshots (rollback needs them).

Credentials from the environment: R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY,
R2_ENDPOINT, R2_BUCKET.
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request

import migrate
from alpmdb import read_db, read_db_raw, write_db, unresolved, parse_dep

ARCHES = {
    "x86_64": {
        "repos": ["system", "world", "galaxy", "lib32"],
        "upstreams": [
            "https://mirror1.artixlinux.org/repos/{repo}/os/{arch}",
            "https://mirrors.dotsrc.org/artix-linux/repos/{repo}/os/{arch}",
            "https://ftp.crifo.org/artix/repos/{repo}/os/{arch}",
            "https://ftp.sh.cvut.cz/artix-linux/{repo}/os/{arch}",
        ],
        "db_ext": ".tar.gz",
        "sigs": True,
        "state": "state/",
    },
    # Armtix: only two public mirrors, xz databases, and no package or
    # database signatures at all (boxes use SigLevel = Never for these repos),
    # so the sha256 check against the database is the only file check there is.
    "aarch64": {
        "repos": ["system", "world", "galaxy", "armtix"],
        "upstreams": [
            "https://armtix.artixlinux.org/repos/{repo}/os/{arch}",
            "https://repo.armtixlinux.org/{repo}/os/{arch}",
        ],
        "db_ext": ".tar.xz",
        "sigs": False,
        "state": "state/aarch64/",
    },
}
# Set from ARCHES by configure(); x86_64 until then.
ARCH = REPOS = UPSTREAMS = DB_FILES = SIGS = STATE = None
UA = "omartix-mirror (+https://github.com/clutchboi556/omartix-mirror)"
CACHE_PKG = "public, max-age=31536000, immutable"
CACHE_DB = "no-cache"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def fetch(url, dest=None, tries=3):
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                if dest is None:
                    return r.read()
                with open(dest, "wb") as f:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                return dest
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = e
        time.sleep(5 * (n + 1))
    raise err


class Store:
    def __init__(self, prefix):
        import boto3
        from botocore.config import Config
        self.s3 = boto3.client(
            "s3", endpoint_url=os.environ["R2_ENDPOINT"], region_name="auto",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            config=Config(retries={"max_attempts": 8, "mode": "adaptive"},
                          max_pool_connections=32))
        self.bucket = os.environ.get("R2_BUCKET", "omartix-mirror")
        self.prefix = prefix

    def k(self, key):
        return self.prefix + key

    def list(self, sub):
        out = {}
        for page in self.s3.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=self.k(sub)):
            for o in page.get("Contents", []):
                out[o["Key"][len(self.prefix):]] = o
        return out

    def get(self, key):
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=self.k(key))["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None

    def put(self, key, data, cache=CACHE_DB, ctype="application/octet-stream"):
        self.s3.put_object(Bucket=self.bucket, Key=self.k(key), Body=data,
                           CacheControl=cache, ContentType=ctype)

    def upload(self, key, path, cache=CACHE_PKG):
        self.s3.upload_file(path, self.bucket, self.k(key),
                            ExtraArgs={"CacheControl": cache,
                                       "ContentType": "application/octet-stream"})

    def delete(self, keys):
        keys = list(keys)
        for i in range(0, len(keys), 1000):
            self.s3.delete_objects(Bucket=self.bucket, Delete={
                "Objects": [{"Key": self.k(x)} for x in keys[i:i + 1000]], "Quiet": True})


def configure(arch):
    global ARCH, REPOS, UPSTREAMS, DB_FILES, SIGS, STATE
    c = ARCHES[arch]
    ARCH, REPOS, UPSTREAMS, SIGS, STATE = arch, list(c["repos"]), c["upstreams"], c["sigs"], c["state"]
    # {r}.db / {r}.files are published as aliases of these
    DB_FILES = ["{r}.db" + c["db_ext"], "{r}.files" + c["db_ext"]]


def db_name(r):
    return DB_FILES[0].format(r=r)


def alias(name):
    return name.removesuffix(ARCHES[ARCH]["db_ext"])


configure("x86_64")


def live_dir(repo):
    return f"artix/{repo}/os/{ARCH}/"


def get_candidate():
    """Databases from the first upstream that serves all repos."""
    for tmpl in UPSTREAMS:
        try:
            dbs = {}
            for r in REPOS:
                base = tmpl.format(repo=r, arch=ARCH)
                dbs[r] = {f.format(r=r): fetch(f"{base}/{f.format(r=r)}") for f in DB_FILES}
            log("upstream", tmpl.split("/{repo}")[0])
            return tmpl, dbs
        except Exception as e:  # noqa: BLE001 - any failure: try the next mirror
            log("upstream failed", tmpl.split("/{repo}")[0], repr(e)[:120])
    sys.exit("no upstream mirror served every database")


def broken_keys(parsed):
    # Compare by dependency NAME so a still-broken dep whose version string
    # moved (gstreamer=1.28.7-2 -> =1.28.8-1) does not count as new breakage.
    return {(r, p, parse_dep(d)[0]) for r, p, d in unresolved(parsed)}


def sync(a):
    st = Store(a.prefix)
    tmpl, dbs = get_candidate()
    parsed = {r: read_db(dbs[r][db_name(r)]) for r in REPOS}
    cand_hash = {r: hashlib.sha256(dbs[r][db_name(r)]).hexdigest() for r in REPOS}

    cur = json.loads(st.get(STATE + "current.json") or "null")
    if cur and cur["db_sha256"] == cand_hash:
        log("no upstream change since snapshot", cur["id"])
        return 0

    bad_before = {tuple(x) for x in cur["unresolved"]} if cur else set()
    upstream_new = sorted(broken_keys(parsed) - bad_before)
    log(f"upstream as is: {len(upstream_new)} new unresolved deps vs published")
    for x in upstream_new[:50]:
        log("  NEW", "/".join(x[:2]), "needs", x[2])
    if cur is None and not a.accept and not a.dry_run:
        log("no published snapshot yet: rerun with --accept to bootstrap with this baseline")
        return 2

    # ---- per-package migration (migrate.py) -----------------------------------
    # Move every package whose move breaks nothing; hold the rest at the
    # published version. --accept (and the bootstrap) take upstream as is.
    held, out_dbs, published = [], dbs, parsed
    if cur is not None and not a.accept:
        old_dbs = snapshot_dbs(st, cur["id"])
        old_parsed = {r: read_db(old_dbs[r][db_name(r)]) for r in REPOS}
        choice, held = migrate.plan(old_parsed, parsed, log, load_ties(st))
        if held:
            comp = ARCHES[ARCH]["db_ext"].rsplit(".", 1)[1]
            out_dbs = {r: {} for r in REPOS}
            for tmpl_name in DB_FILES:
                merged = migrate.merge_raw(
                    {r: read_db_raw(old_dbs[r][tmpl_name.format(r=r)]) for r in REPOS},
                    {r: read_db_raw(dbs[r][tmpl_name.format(r=r)]) for r in REPOS}, choice)
                for r in REPOS:
                    out_dbs[r][tmpl_name.format(r=r)] = write_db(merged[r], comp)
            published = {r: read_db(out_dbs[r][db_name(r)]) for r in REPOS}
    bad_now = broken_keys(published)
    # by (package, dependency) like migrate.plan: a package that changed repo
    # with an old breakage is not new breakage
    new_bad = sorted(x for x in bad_now - bad_before if not any(x[1:] == y[1:] for y in bad_before))
    if new_bad and not a.accept and cur is not None:
        # migrate.plan guarantees this cannot happen; refuse rather than trust it
        for x in new_bad[:20]:
            log("  MERGED SET BREAKS", "/".join(x[:2]), "needs", x[2])
        sys.exit(f"merged set has {len(new_bad)} new unresolved deps; not publishing")

    prev_since = {n: h["since"] for h in (cur or {}).get("held_units", []) for n in h["names"]}
    for h in held:
        h["since"] = min([prev_since[n] for n in h["names"] if n in prev_since] or [now()])
    stale = [h for h in held if now_dt() - dt.datetime.fromisoformat(h["since"]) > dt.timedelta(days=a.stale_days)]
    if held:
        log(f"PARTIAL: {len(held)} units held at the published version:")
        for h in held:
            log("  hold", " ".join(h["names"]), "since", h["since"], "--", "; ".join(h["why"][:3]))

    # ---- packages -------------------------------------------------------------
    have = {k for r in REPOS for k in st.list(live_dir(r))}
    todo = []  # (repo, filename, sha256, size)
    for r in REPOS:
        for f in published[r].values():
            fn = f["FILENAME"][0]
            if live_dir(r) + fn not in have:
                todo.append((r, fn, f["SHA256SUM"][0], int(f["CSIZE"][0])))
    total = sum(t[3] for t in todo)
    log(f"packages to upload: {len(todo)} ({total / 1e9:.1f} GB)")
    if a.max_new is not None and len(todo) > a.max_new:
        sys.exit(f"refusing: {len(todo)} new packages > --max-new {a.max_new}")
    if a.dry_run:
        return 0

    def one(t):
        """None when uploaded; "UPSTREAM-BAD ..." when every mirror gives the
        same wrong answer: the same file contradicting upstream's own database
        (Artix rebuilt without a version bump and the db kept the old entry),
        or 404 for a file the database lists. Any other string is a failure
        that blocks publishing (timeouts, mirrors disagreeing)."""
        r, fn, sha, size = t
        with tempfile.TemporaryDirectory(dir=a.tmp) as td:
            p = os.path.join(td, fn)
            src, last, outcomes = None, None, set()  # per mirror: ("served", hash) / ("missing",) / ("error",)
            for tm in [tmpl] + [u for u in UPSTREAMS if u != tmpl]:
                base = tm.format(repo=r, arch=ARCH)
                try:
                    fetch(f"{base}/{fn}", p)
                except urllib.error.HTTPError as e:
                    last = repr(e)[:160]
                    outcomes.add(("missing",) if e.code == 404 else ("error",))
                    continue
                except Exception as e:  # noqa: BLE001
                    last = repr(e)[:160]
                    outcomes.add(("error",))
                    continue
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    while chunk := fh.read(1 << 20):
                        h.update(chunk)
                if h.hexdigest() == sha and os.path.getsize(p) == size:
                    src = base
                    break
                outcomes.add(("served", h.hexdigest()))
                last = f"hash/size mismatch from {base}"
            if src is None:
                # every mirror agrees on the same wrong answer: upstream's bug
                if len(outcomes) == 1:
                    (o,) = outcomes
                    if o[0] == "served":
                        return f"UPSTREAM-BAD {r}/{fn}: every mirror serves {o[1][:16]}, db says {sha[:16]}"
                    if o[0] == "missing":
                        return f"UPSTREAM-BAD {r}/{fn}: listed in the db, missing (404) on every mirror"
                return f"{r}/{fn}: {last}"
            sig = None
            if SIGS:
                try:
                    sig = fetch(f"{src}/{fn}.sig")
                except urllib.error.HTTPError:
                    pass
            # upload errors are ours (credentials, R2), not the mirror's: raise.
            # .sig first: a package must never be visible without its signature
            if sig is not None:
                st.put(live_dir(r) + fn + ".sig", sig, cache=CACHE_PKG)
            st.upload(live_dir(r) + fn, p)
            return None

    done = 0
    errors = []
    ex = cf.ThreadPoolExecutor(a.jobs)
    try:
        results = ex.map(one, todo)
        for err in results:
            done += 1
            if err:
                errors.append(err)
                log("FAIL", err)
            if done % 200 == 0:
                log(f"  {done}/{len(todo)}")
    except BaseException:
        ex.shutdown(wait=True, cancel_futures=True)  # stop queued work, then re-raise
        raise
    ex.shutdown()
    upstream_bad = [e for e in errors if e.startswith("UPSTREAM-BAD ")]
    errors = [e for e in errors if not e.startswith("UPSTREAM-BAD ")]
    if errors:
        # mirrors sometimes throttle after a long run: one slow, serial retry
        failed = {e.split(": ", 1)[0] for e in errors}
        retry = [t for t in todo if f"{t[0]}/{t[1]}" in failed]
        log(f"retrying {len(retry)} failed packages one at a time")
        time.sleep(30)
        again = [e for e in map(one, retry) if e]
        upstream_bad += [e for e in again if e.startswith("UPSTREAM-BAD ")]
        errors = [e for e in again if not e.startswith("UPSTREAM-BAD ")]
        for e in errors:
            log("FAIL again", e)
    upstream_bad.sort()
    for e in upstream_bad:
        log("skip", e)
    if len(upstream_bad) > a.max_upstream_bad:
        errors.append(f"{len(upstream_bad)} upstream-inconsistent files > --max-upstream-bad {a.max_upstream_bad}")
    if errors:
        log(f"{len(errors)} packages failed; databases NOT published")
        return 1

    # ---- databases ------------------------------------------------------------
    state = {"upstream": tmpl.split("/{repo}")[0],
             "db_sha256": cand_hash, "unresolved": sorted(bad_now),
             "packages": sum(len(p) for p in published.values()),
             "accepted_new_unresolved": new_bad if a.accept else [],
             "held_units": held,
             "upstream_bad_files": upstream_bad}
    sid = write_snapshot(st, out_dbs, state, upstream_new)
    log("PUBLISHED snapshot", sid, f"(partial: {len(held)} units held)" if held else "")
    summary(f"**Published** {ARCH} `{sid}` from {state['upstream']}: {len(todo)} new packages "
            f"({total / 1e9:.1f} GB), {state['packages']} total." +
            (f" {len(upstream_bad)} files skipped: upstream serves a different build than its db lists." if upstream_bad else "") +
            (f"\n\n**{len(held)} units held** at the published version (their move would break something):\n\n" +
             "\n".join(f"- `{' '.join(h['names'])}` since {h['since']}: " + "; ".join(h["why"][:3]) for h in held)
             if held else ""))
    if stale:
        # A warning, not a failed run: the dashboard's mirror-held alert already
        # reports long holds, and a red run here would sit on the same open CI
        # alert a real sync failure (R2 key, upstream down) needs to raise.
        print(f"::warning::{len(stale)} units held for over {a.stale_days} days: "
              + ", ".join(h["names"][0] for h in stale) + f" (see {STATE}held.json)")
    elif held:
        print(f"::warning::published with {len(held)} units held (see summary)")
    return 0


def write_snapshot(st, out_dbs, state, upstream_new):
    """Store out_dbs as a new snapshot, make it live, record state; returns its id."""
    sid = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for r in REPOS:
        for name, data in out_dbs[r].items():
            st.put(f"{STATE}snapshots/{sid}/{r}/{name}", data)
    publish_dbs(st, sid)
    state = {"id": sid, "time": now(), **state,
             "published_db_sha256": {r: hashlib.sha256(out_dbs[r][db_name(r)]).hexdigest() for r in REPOS}}
    blob = json.dumps(state, indent=1).encode()
    st.put(f"{STATE}snapshots/{sid}/state.json", blob, ctype="application/json")
    st.put(STATE + "current.json", blob, ctype="application/json")
    hist = json.loads(st.get(STATE + "history.json") or "[]")
    hist.append({"id": sid, "time": state["time"], "db_sha256": state["db_sha256"]})
    st.put(STATE + "history.json", json.dumps(hist, indent=1).encode(), ctype="application/json")
    held = state["held_units"]
    if held:
        info = {"time": min(h["since"] for h in held), "partial": True, "snapshot": sid,
                "units": held, "new_unresolved": upstream_new, "db_sha256": state["db_sha256"]}
        st.put(STATE + "held.json", json.dumps(info, indent=1).encode(), ctype="application/json")
    else:
        st.delete([STATE + "held.json"])
    return sid


def load_ties(st):
    """<state>ties.json: [[name, ...], ...] packages that move only together."""
    ties = json.loads(st.get(STATE + "ties.json") or "[]")
    for t in ties:
        log("tie:", " ".join(t))
    return ties


def snapshot_dbs(st, sid):
    out = {r: {name: st.get(f"{STATE}snapshots/{sid}/{r}/{name}")
               for name in [x.format(r=r) for x in DB_FILES]} for r in REPOS}
    missing = [f"{r}/{n}" for r in REPOS for n, d in out[r].items() if d is None]
    if missing:
        sys.exit(f"snapshot {sid} lacks {missing}")
    return out


def regate(a):
    """Re-run the gate from an earlier snapshot to the upstream the live one was
    gated from (unchanged since) and publish the result: for when the gate let
    through something it should have held (2026-12-15: aarch64 20261213T002421Z shipped ffmpeg, webkit2gtk-4.1 and
    others linked against a libjxl 0.13 it held back). Everything the gate now
    holds goes back to its version in BASE; the upstream hash is kept, so the
    next sync still waits for an upstream change and then gates from here."""
    st = Store(a.prefix)
    cur = json.loads(st.get(STATE + "current.json") or "null")
    if cur is None:
        sys.exit("nothing published")
    _tmpl, up_dbs = get_candidate()
    if {r: hashlib.sha256(up_dbs[r][db_name(r)]).hexdigest() for r in REPOS} != cur["db_sha256"]:
        sys.exit("upstream changed since the live snapshot: sync instead")
    base_dbs, cur_dbs = snapshot_dbs(st, a.base), snapshot_dbs(st, cur["id"])
    base_p = {r: read_db(base_dbs[r][db_name(r)]) for r in REPOS}
    cur_p = {r: read_db(cur_dbs[r][db_name(r)]) for r in REPOS}
    choice, held = migrate.plan(base_p, {r: read_db(up_dbs[r][db_name(r)]) for r in REPOS}, log, load_ties(st))

    comp = ARCHES[ARCH]["db_ext"].rsplit(".", 1)[1]
    out_dbs = {r: {} for r in REPOS}
    for tmpl_name in DB_FILES:
        merged = migrate.merge_raw(
            {r: read_db_raw(base_dbs[r][tmpl_name.format(r=r)]) for r in REPOS},
            {r: read_db_raw(up_dbs[r][tmpl_name.format(r=r)]) for r in REPOS}, choice)
        for r in REPOS:
            out_dbs[r][tmpl_name.format(r=r)] = write_db(merged[r], comp)
    published = {r: read_db(out_dbs[r][db_name(r)]) for r in REPOS}
    bp, bc = migrate.by_name(published), migrate.by_name(cur_p)
    back = sorted(x for x in set(bp) | set(bc) if migrate._key(bp.get(x)) != migrate._key(bc.get(x)))
    log(f"regate from {a.base}: {len(back)} packages change vs {cur['id']}:", " ".join(back))
    bad_now = broken_keys(published)
    bad_before = {tuple(x) for x in cur["unresolved"]}
    new_bad = sorted(x for x in bad_now - bad_before if not any(x[1:] == y[1:] for y in bad_before))
    if new_bad:
        sys.exit(f"regated set breaks {new_bad[:10]}; not publishing")
    have = {k for r in REPOS for k in st.list(live_dir(r))}
    # only what changes: the live set already carries upstream's 404s
    lost = [f"{r}/{f['FILENAME'][0]}" for r in REPOS for x, f in published[r].items()
            if x in back and live_dir(r) + f["FILENAME"][0] not in have]
    if lost:
        sys.exit(f"{len(lost)} package files gone from the bucket (gc?): {lost[:10]}")
    prev_since = {n: h["since"] for h in cur.get("held_units", []) for n in h["names"]}
    for h in held:
        h["since"] = min([prev_since[n] for n in h["names"] if n in prev_since] or [now()])
    if a.dry_run:
        return 0
    state = {**{k: cur[k] for k in ("upstream", "db_sha256", "upstream_bad_files") if k in cur},
             "unresolved": sorted(bad_now), "packages": sum(len(p) for p in published.values()),
             "accepted_new_unresolved": [], "held_units": held,
             "regated": {"from": a.base, "of": cur["id"], "back": back}}
    sid = write_snapshot(st, out_dbs, state, [])
    log("PUBLISHED regated snapshot", sid)
    summary(f"**Regated** {ARCH} `{cur['id']}` from `{a.base}` as `{sid}`: {len(back)} packages changed: "
            + ", ".join(f"`{x}`" for x in back))
    return 0


def publish_dbs(st, sid):
    """Copy a snapshot's databases to the live paths (and the .db/.files aliases)."""
    for r in REPOS:
        for name in [x.format(r=r) for x in DB_FILES]:
            data = st.get(f"{STATE}snapshots/{sid}/{r}/{name}")
            if data is None:
                sys.exit(f"snapshot {sid} lacks {r}/{name}")
            for key in (name, alias(name)):
                st.put(live_dir(r) + key, data)


def rollback(a):
    st = Store(a.prefix)
    snap = st.get(f"{STATE}snapshots/{a.snapshot}/state.json")
    if snap is None:
        sys.exit(f"no state for snapshot {a.snapshot}")
    publish_dbs(st, a.snapshot)
    cur = json.loads(snap)
    cur["rolled_back_at"] = now()
    st.put(STATE + "current.json", json.dumps(cur, indent=1).encode(), ctype="application/json")
    log("live databases now from snapshot", a.snapshot,
        "(the next sync compares upstream against this one)")


def gc(a):
    st = Store(a.prefix)
    hist = json.loads(st.get(STATE + "history.json") or "[]")
    keep_ids = [h["id"] for h in hist[-a.keep:]]
    cur = json.loads(st.get(STATE + "current.json") or "null")
    if cur is None:
        # nothing published yet (a new architecture): keep everything, since
        # an empty keep set would delete every uploaded package
        log(f"gc: no published {ARCH} snapshot; nothing to do")
        return 0
    if cur["id"] not in keep_ids:
        keep_ids.append(cur["id"])
    keep = set()
    for sid in keep_ids:
        for r in REPOS:
            data = st.get(f"{STATE}snapshots/{sid}/{r}/{db_name(r)}")
            if data is None:
                sys.exit(f"snapshot {sid} lacks {r}.db; refusing to gc")
            for f in read_db(data).values():
                keep.add(live_dir(r) + f["FILENAME"][0])
                keep.add(live_dir(r) + f["FILENAME"][0] + ".sig")
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=a.grace_days)
    dbnames = {live_dir(r) + n for r in REPOS for x in DB_FILES
               for n in (x.format(r=r), alias(x.format(r=r)))}
    drop = [k for r in REPOS for k, o in st.list(live_dir(r)).items()
            if k not in keep and k not in dbnames and o["LastModified"] < cutoff]
    gone = sum(o["Size"] for r in REPOS for k, o in st.list(live_dir(r)).items() if k in set(drop))
    log(f"gc: keeping snapshots {keep_ids}; deleting {len(drop)} files ({gone / 1e9:.1f} GB)")
    old_snaps = [h["id"] for h in hist[:-a.keep] if h["id"] not in keep_ids]
    if not a.dry_run:
        st.delete(drop)
        for sid in old_snaps:
            st.delete(st.list(f"{STATE}snapshots/{sid}/"))
    return 0


def status(a):
    st = Store(a.prefix)
    for name in ("current", "held"):
        d = json.loads(st.get(f"{STATE}{name}.json") or "null")
        if d:
            d.pop("unresolved", None)
        print(name, json.dumps(d, indent=1))


def summary(md):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(md + "\n")


def now_dt():
    return dt.datetime.now(dt.timezone.utc)


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default="", help="key prefix in the bucket (tests)")
    ap.add_argument("--arch", default="x86_64", choices=sorted(ARCHES))
    ap.add_argument("--repos", default=None, help="subset, for tests only")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--accept", action="store_true", help="publish upstream as is, new unresolved deps and all / bootstrap")
    s.add_argument("--max-new", type=int)
    s.add_argument("--stale-days", type=int, default=2)
    s.add_argument("--max-upstream-bad", type=int, default=50,
                   help="publish anyway if at most this many files contradict upstream's own db")
    s.add_argument("--jobs", type=int, default=16)
    s.add_argument("--tmp", default=None)
    g = sub.add_parser("gc")
    g.add_argument("--keep", type=int, default=3)
    g.add_argument("--grace-days", type=int, default=7)
    g.add_argument("--dry-run", action="store_true")
    r = sub.add_parser("rollback")
    r.add_argument("snapshot")
    sub.add_parser("status")
    rg = sub.add_parser("regate", help="re-gate the live snapshot from an earlier one")
    rg.add_argument("base")
    rg.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    configure(a.arch)
    if a.repos:
        REPOS[:] = a.repos.split(",")
    log("arch", ARCH, "repos", ",".join(REPOS))
    return {"sync": sync, "gc": gc, "rollback": rollback, "status": status, "regate": regate}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
