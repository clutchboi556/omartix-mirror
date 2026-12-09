"""Read pacman sync databases and check that every dependency resolves.

Stdlib only. vercmp is a port of libalpm's alpm_pkg_vercmp (rpmvercmp)."""
import io
import re
import tarfile


def _rpmvercmp(a, b):
    if a == b:
        return 0
    i = j = 0
    while i < len(a) and j < len(b):
        while i < len(a) and not a[i].isalnum():
            i += 1
        while j < len(b) and not b[j].isalnum():
            j += 1
        if i >= len(a) or j >= len(b):
            break
        # a separator-length tie-break, as libalpm does
        isnum = a[i].isdigit()
        si, sj = i, j
        if isnum:
            while i < len(a) and a[i].isdigit():
                i += 1
            while j < len(b) and b[j].isdigit():
                j += 1
        else:
            while i < len(a) and a[i].isalpha():
                i += 1
            while j < len(b) and b[j].isalpha():
                j += 1
        sa, sb = a[si:i], b[sj:j]
        if not sb:
            return 1 if isnum else -1
        if isnum:
            sa, sb = sa.lstrip("0"), sb.lstrip("0")
            if len(sa) != len(sb):
                return 1 if len(sa) > len(sb) else -1
        if sa != sb:
            return 1 if sa > sb else -1
    ra, rb = a[i:], b[j:]
    if not ra and not rb:
        return 0
    # "1.0" vs "1.0a": alpha suffix is older; numeric suffix is newer
    if (not ra and not rb[:1].isalpha()) or ra[:1].isalpha():
        return -1
    return 1


def _split_evr(v):
    epoch, _, rest = v.rpartition(":") if ":" in v else ("0", "", v)
    epoch = epoch or "0"
    ver, _, rel = rest.rpartition("-") if "-" in rest else (rest, "", None)
    return epoch, ver, rel


def vercmp(a, b):
    if a == b:
        return 0
    ea, va, ra = _split_evr(a)
    eb, vb, rb = _split_evr(b)
    r = _rpmvercmp(ea, eb) or _rpmvercmp(va, vb)
    if r == 0 and ra is not None and rb is not None:
        r = _rpmvercmp(ra, rb)
    return r


_DEP = re.compile(r"^([^<>=]+)(?:(<=|>=|=|<|>)(.+))?$")


def parse_dep(s):
    s = s.split(":", 1)[0].strip() if ": " in s else s.strip()  # optdepends-style descr
    m = _DEP.match(s)
    return m.group(1), m.group(2), m.group(3)


def read_db_raw(data):
    """{name: (fields, [(TarInfo, bytes or None)])} from a .db or .files
    (tar, any compression): each package's parsed desc plus every member of
    its directory, so a database can be rebuilt from a mix of packages."""
    groups, descs = {}, {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as t:
        for m in t:
            top = m.name.split("/", 1)[0]
            body = t.extractfile(m).read() if m.isfile() else None
            groups.setdefault(top, []).append((m, body))
            if m.name.endswith("/desc"):
                descs[top] = _parse_desc(body)
    return {f["NAME"][0]: (f, groups[top]) for top, f in descs.items()}


def _parse_desc(body):
    fields, key = {}, None
    for line in body.decode().splitlines():
        if line.startswith("%") and line.endswith("%"):
            key = line[1:-1]
            fields[key] = []
        elif line and key:
            fields[key].append(line)
    return fields


def read_db(data):
    """{name: {field: [values]}} from a .db (tar, any compression)."""
    return {n: f for n, (f, _) in read_db_raw(data).items()}


def write_db(entries, comp):
    """A database from read_db_raw-style entries: {name: (fields, members)}.
    comp: "gz" or "xz". Members keep their metadata; order is by name."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:" + comp, format=tarfile.GNU_FORMAT) as t:
        for name in sorted(entries):
            for m, body in entries[name][1]:
                t.addfile(m, io.BytesIO(body) if body is not None else None)
    return buf.getvalue()


def _satisfies(ver, op, want):
    if op is None:
        return True
    if ver is None:  # unversioned provide only satisfies unversioned deps
        return False
    c = vercmp(ver, want)
    return {"=": c == 0, ">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0}[op]


def provider_index(repos):
    """dep name -> [(package name, version or None)] over every repo."""
    index = {}
    for pkgs in repos.values():
        for name, f in pkgs.items():
            index.setdefault(name, []).append((name, f["VERSION"][0]))
            for p in f.get("PROVIDES", []):
                n, op, v = parse_dep(p)
                index.setdefault(n, []).append((name, v if op == "=" else None))
    return index


def satisfiers(index, dep):
    """Names of the packages in provider_index that satisfy dep."""
    n, op, v = parse_dep(dep)
    return {pkg for pkg, have in index.get(n, []) if _satisfies(have, op, v)}


def unresolved(repos):
    """repos: {repo: {name: fields}}. Returns {(repo, pkg, dep-string)} that
    nothing in any of the repos satisfies."""
    index = provider_index(repos)
    bad = set()
    for repo, pkgs in repos.items():
        for name, f in pkgs.items():
            for d in f.get("DEPENDS", []):
                if not satisfiers(index, d):
                    bad.add((repo, name, d))
    return bad
