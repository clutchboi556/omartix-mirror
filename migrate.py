"""Per-package migration: move every package that can move, hold the rest.

Upstream (Artix, Armtix) publishes library transitions in pieces: protobuf
bumps its soname, then over hours or days everything linked against it is
rebuilt. A whole-database gate has to choose between holding every update
until the last straggler lands and publishing a set where some packages
cannot be installed. This does what Debian's britney does for
unstable -> testing, in the small:

  * A package's *unit* is everything that must move with it: all packages
    built from the same pkgbase (old or new), joined transitively.
  * Start with every changed unit at its new version. Wherever that leaves a
    dependency unsatisfied that the published snapshot satisfied, hold back
    a unit that caused it: the broken package's own unit if it changed,
    otherwise the changed units that satisfied the dependency before. Repeat
    until nothing new is broken.

Holding only ever moves units back to what is published now, and all units
at their published version is the published snapshot itself, so this always
ends with a set that breaks nothing the published one did not. Breakage
upstream already had (a few dozen obscure packages) is compared by
(package, dependency name) and carried as it is, as the old gate did.

  * A changed unit also stays back while it names, without a soname, a held
    library whose soname changes: it was built against the new one. Sonames
    catch most transitions, but not a library a package forgot to declare
    (Armtix ffmpeg 9.1 names libjxl and libplacebo without libjxl.so= or
    libplacebo.so=, moved while both were held, and published an ffmpeg
    that cannot link; 2026-12-15).
  * Ties (<state>ties.json, kept by hand) join units that must move together
    for a link no database shows: sndio 1.11 moved without mpv 0.42 and
    ffmpeg 9.1, whose held builds need libsndio.so.7 (2026-12-15). That
    direction, a library moving ahead of packages built for its old soname,
    cannot be told from the databases: some libraries' provides carry the
    full version (woff2, poppler), and guessing from build dates held 83
    units where 45 were needed.

What it does not see: a runtime need the package does not declare at all,
not even by name.
"""
from alpmdb import parse_dep, provider_index, satisfiers, unresolved


class UF:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        self.p[self.find(a)] = self.find(b)


def by_name(repos):
    """{name: {repo: fields}}: one package may sit in two repos, or move."""
    out = {}
    for r, pkgs in repos.items():
        for n, f in pkgs.items():
            out.setdefault(n, {})[r] = f
    return out


def _key(entries):
    return sorted((r, f["FILENAME"][0]) for r, f in (entries or {}).items())


def plan(old, new, log=lambda *a: None, ties=()):
    """old: the published {repo: {name: fields}}; new: upstream's.

    Returns (choice, held):
      choice  {name: "old" | "new"} for every name in either side
      held    [{"names": [...], "why": ["pkg needs dep", ...]}], one per held unit
    """
    o, n = by_name(old), by_name(new)
    names = set(o) | set(n)
    changed = {x for x in names if _key(o.get(x)) != _key(n.get(x))}

    uf = UF()
    for side in (o, n):
        for x, entries in side.items():
            for f in entries.values():
                uf.union(x, "base:" + f.get("BASE", [x])[0])
    for group in ties:
        for x in group[1:]:
            uf.union(x, group[0])
    unit = {x: uf.find(x) for x in names}
    members = {}
    for x in names:
        members.setdefault(unit[x], []).append(x)
    changed_units = {unit[x] for x in changed}

    base_bad = {(p, parse_dep(d)[0]) for _r, p, d in unresolved(old)}
    old_index = provider_index(old)
    held = {}  # unit -> [why]

    def view():
        out = {r: {} for r in set(old) | set(new)}
        for x in names:
            side = o if (unit[x] in held or unit[x] not in changed_units) else n
            for r, f in (side.get(x) or {}).items():
                out[r][x] = f
        return out

    def sonames(side, x):
        return {p for f in (side.get(x) or {}).values() for p in f.get("PROVIDES", [])
                if ".so" in parse_dep(p)[0]}

    def coupled(cur):
        """[(unit to hold, why)]: moving packages that name a held library
        without its soname, across a soname change of that library."""
        out = []
        # a moving package that names a held library whose soname changes was
        # built against the new library: it waits for it. Only soname changes:
        # a held harfbuzz at the same soname does not tie what names it
        held_libs = {x for x in changed if unit[x] in held and sonames(o, x) != sonames(n, x)}
        for r in sorted(cur):
            for x, f in sorted(cur[r].items()):
                u = unit[x]
                for d in f.get("DEPENDS", []):
                    dn, op, _v = parse_dep(d)
                    if op or unit.get(dn, u) == u:
                        continue  # versioned and soname deps are the resolver's
                    if dn in held_libs and u in changed_units and u not in held:
                        out.append((u, f"{x} built against {dn} (held)"))
        return out

    rounds = 0
    while True:
        rounds += 1
        cur = view()
        bad = sorted((r, p, d) for r, p, d in unresolved(cur) if (p, parse_dep(d)[0]) not in base_bad)
        if not bad:
            tied = [(u, why) for u, why in coupled(cur) if u not in held or why not in held[u]]
            if not tied:
                break
            for u, why in tied:
                held.setdefault(u, []).append(why)
            continue
        progress = False
        for _r, p, d in bad:
            why = f"{p} needs {d}"
            u = unit[p]
            if u in changed_units and u not in held:
                culprits = {u}
            else:
                # p did not move (or is already held): blame whatever moved
                # out from under it, i.e. the changed units that used to
                # satisfy the dependency in the published set
                culprits = {unit[s] for s in satisfiers(old_index, d)} & changed_units
                culprits -= set(held)
            for c in culprits:
                held.setdefault(c, []).append(why)
                progress = True
        if not progress:
            # cannot happen by the argument in the module docstring; never
            # publish breakage on the strength of an argument
            log("migrate: no unit to blame for", bad[:5], "- holding everything")
            for c in changed_units:
                held.setdefault(c, ["fallback: unattributable breakage"])
            continue
    log(f"migrate: {len(changed_units)} changed units, {len(held)} held, {rounds} rounds")

    choice = {x: ("old" if (unit[x] in held or unit[x] not in changed_units) else "new") for x in names}
    out = []
    for u, why in held.items():
        ms = sorted(x for x in members[u] if x in changed)
        out.append({"names": ms, "why": sorted(set(why))})
    out.sort(key=lambda h: h["names"])
    return choice, out


def merge_raw(old_raw, new_raw, choice):
    """Per repo: {name: (fields, members)} taking each name from its chosen side."""
    out = {}
    for r in set(old_raw) | set(new_raw):
        src = {"old": old_raw.get(r, {}), "new": new_raw.get(r, {})}
        out[r] = {x: src[c][x] for x, c in choice.items() if x in src[c]}
    return out
