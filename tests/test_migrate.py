import os
import sys
import tarfile
import io
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from alpmdb import read_db, read_db_raw, write_db, unresolved  # noqa: E402
from migrate import plan, merge_raw  # noqa: E402


def pkg(name, ver, depends=(), provides=(), base=None):
    f = {"NAME": [name], "VERSION": [ver], "FILENAME": [f"{name}-{ver}-x86_64.pkg.tar.zst"]}
    if base:
        f["BASE"] = [base]
    if depends:
        f["DEPENDS"] = list(depends)
    if provides:
        f["PROVIDES"] = list(provides)
    return f


def repo(*pkgs):
    return {p["NAME"][0]: p for p in pkgs}


def apply(old, new, choice):
    out = {r: {} for r in set(old) | set(new)}
    for n, c in choice.items():
        src = old if c == "old" else new
        for r in src:
            if n in src[r]:
                out[r][n] = src[r][n]
    return out


class Plan(unittest.TestCase):
    def test_soname_straggler_holds_the_transition(self):
        old = {"world": repo(
            pkg("protobuf", "36.1-1", provides=["libprotobuf.so=36.1.0-64"]),
            pkg("usbguard", "1.1.4-11", depends=["libprotobuf.so=36.1.0-64"]),
            pkg("libphonenumber", "9.0.38-1", depends=["libprotobuf.so=36.1.0-64"]),
            pkg("firefox", "140-1"))}
        new = {"world": repo(
            pkg("protobuf", "36.2-1", provides=["libprotobuf.so=36.2.0-64"]),
            pkg("usbguard", "1.1.4-12", depends=["libprotobuf.so=36.2.0-64"]),
            pkg("libphonenumber", "9.0.38-1", depends=["libprotobuf.so=36.1.0-64"]),
            pkg("firefox", "141-1"))}
        choice, held = plan(old, new)
        self.assertEqual(choice["firefox"], "new")
        self.assertEqual(choice["protobuf"], "old")
        self.assertEqual(choice["usbguard"], "old")
        self.assertEqual({tuple(h["names"]) for h in held}, {("protobuf",), ("usbguard",)})
        self.assertFalse(unresolved(apply(old, new, choice)))

    def test_undeclared_soname_moves_with_its_library(self):
        # Armtix ffmpeg 9.1 named libjxl without libjxl.so=; libjxl 0.13 was
        # held (old hyprgraphics needs libjxl.so=0.12), so ffmpeg must wait
        old = {"world": repo(
            pkg("libjxl", "0.12.0-1", provides=["libjxl.so=0.12-64"]),
            pkg("hyprgraphics", "0.5.1-4", depends=["libjxl.so=0.12-64"]),
            pkg("ffmpeg", "2:9.0.2-2", depends=["libjxl", "glibc"]),
            pkg("glibc", "2.44-1"))}
        new = {"world": repo(
            pkg("libjxl", "0.13.0-1", provides=["libjxl.so=0.13-64"]),
            pkg("hyprgraphics", "0.5.1-4", depends=["libjxl.so=0.12-64"]),
            pkg("ffmpeg", "2:9.1-2", depends=["libjxl", "glibc"]),
            pkg("glibc", "2.44-2"))}
        choice, held = plan(old, new)
        self.assertEqual(choice["libjxl"], "old")
        self.assertEqual(choice["ffmpeg"], "old")
        self.assertEqual(choice["glibc"], "new")
        self.assertIn("ffmpeg built against libjxl (held)", [w for h in held for w in h["why"]])
        # once libjxl can move, ffmpeg moves with it
        new["world"]["hyprgraphics"] = pkg("hyprgraphics", "0.5.1-5", depends=["libjxl.so=0.13-64"])
        choice, held = plan(old, new)
        self.assertEqual(held, [])

    def test_tie_moves_units_together(self):
        # sndio 1.11 (libsndio.so=9) moved while mpv, which names sndio
        # without libsndio.so=, was held at a build linked to libsndio.so.7
        old = {"world": repo(
            pkg("sndio", "1.10.0-1", provides=["libsndio.so=7-64"]),
            pkg("mpv", "1:0.41.0-6", depends=["sndio", "libplacebo.so=360-64"]),
            pkg("libplacebo", "7.360.1-7", provides=["libplacebo.so=360-64"]),
            pkg("jellyfin-ffmpeg", "7-1", depends=["libplacebo.so=360-64"]))}
        new = {"world": repo(
            pkg("sndio", "1.11.0-1", provides=["libsndio.so=9-64"]),
            pkg("mpv", "1:0.42.0-3", depends=["sndio", "libplacebo.so=387-64"]),
            pkg("libplacebo", "7.387.0-1", provides=["libplacebo.so=387-64"]),
            pkg("jellyfin-ffmpeg", "7-1", depends=["libplacebo.so=360-64"]))}
        choice, _ = plan(old, new)
        self.assertEqual(choice["sndio"], "new")  # the databases cannot tell
        choice, held = plan(old, new, ties=[["sndio", "mpv"]])
        self.assertEqual((choice["sndio"], choice["mpv"]), ("old", "old"))
        new["world"]["jellyfin-ffmpeg"] = pkg("jellyfin-ffmpeg", "7-2", depends=["libplacebo.so=387-64"])
        choice, held = plan(old, new, ties=[["sndio", "mpv"]])
        self.assertEqual(held, [])

    def test_whole_transition_moves_once_complete(self):
        old = {"world": repo(
            pkg("protobuf", "36.1-1", provides=["libprotobuf.so=36.1.0-64"]),
            pkg("usbguard", "1.1.4-11", depends=["libprotobuf.so=36.1.0-64"]))}
        new = {"world": repo(
            pkg("protobuf", "36.2-1", provides=["libprotobuf.so=36.2.0-64"]),
            pkg("usbguard", "1.1.4-12", depends=["libprotobuf.so=36.2.0-64"]))}
        choice, held = plan(old, new)
        self.assertEqual(held, [])
        self.assertEqual(set(choice.values()), {"new"})

    def test_new_broken_package_is_not_added(self):
        old = {"world": repo(pkg("hyprtoolkit", "0.7-1", provides=["libhyprtoolkit.so=7-64"]))}
        new = {"world": repo(
            pkg("hyprtoolkit", "0.8-1", provides=["libhyprtoolkit.so=8-64"]),
            pkg("hyprpwcenter", "0.1-1", depends=["libhyprtoolkit.so=7-64"]))}
        choice, held = plan(old, new)
        self.assertEqual(choice["hyprtoolkit"], "new")
        self.assertEqual(choice["hyprpwcenter"], "old")  # i.e. absent
        self.assertNotIn("hyprpwcenter", apply(old, new, choice)["world"])

    def test_split_packages_move_together(self):
        old = {"world": repo(pkg("libfoo", "1-1", base="foo", provides=["libfoo.so=1-64"]),
                             pkg("foo-tools", "1-1", base="foo", depends=["libfoo.so=1-64"]),
                             pkg("bar", "1-1", depends=["libfoo.so=1-64"]))}
        new = {"world": repo(pkg("libfoo", "2-1", base="foo", provides=["libfoo.so=2-64"]),
                             pkg("foo-tools", "2-1", base="foo", depends=["libfoo.so=2-64"]),
                             pkg("bar", "1-1", depends=["libfoo.so=1-64"]))}
        choice, held = plan(old, new)
        self.assertEqual(choice["libfoo"], "old")
        self.assertEqual(choice["foo-tools"], "old")
        self.assertEqual(held[0]["names"], ["foo-tools", "libfoo"])

    def test_existing_breakage_does_not_hold(self):
        old = {"galaxy": repo(pkg("orphan", "1-1", depends=["gone"]), pkg("a", "1-1"))}
        new = {"galaxy": repo(pkg("orphan", "1-1", depends=["gone"]), pkg("a", "2-1"))}
        choice, held = plan(old, new)
        self.assertEqual(held, [])
        self.assertEqual(choice["a"], "new")

    def test_move_between_repos(self):
        old = {"world": repo(pkg("x", "1-1")), "galaxy": {}}
        new = {"world": {}, "galaxy": repo(pkg("x", "2-1"))}
        choice, _ = plan(old, new)
        got = apply(old, new, choice)
        self.assertNotIn("x", got["world"])
        self.assertEqual(got["galaxy"]["x"]["VERSION"], ["2-1"])

    def test_removal_held_when_still_needed(self):
        old = {"world": repo(pkg("libold", "1-1"), pkg("app", "1-1", depends=["libold"]))}
        new = {"world": repo(pkg("app", "1-1", depends=["libold"]))}
        choice, held = plan(old, new)
        self.assertEqual(choice["libold"], "old")


def tar_db(pkgs, comp, files=False):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:" + comp) as t:
        for f in pkgs:
            d = f"{f['NAME'][0]}-{f['VERSION'][0]}"
            di = tarfile.TarInfo(d)
            di.type = tarfile.DIRTYPE
            t.addfile(di)
            body = "".join(f"%{k}%\n" + "\n".join(v) + "\n\n" for k, v in f.items()).encode()
            ti = tarfile.TarInfo(d + "/desc")
            ti.size = len(body)
            t.addfile(ti, io.BytesIO(body))
            if files:
                fb = b"%FILES%\nusr/\nusr/bin/x\n"
                ti = tarfile.TarInfo(d + "/files")
                ti.size = len(fb)
                t.addfile(ti, io.BytesIO(fb))
    return buf.getvalue()


class Databases(unittest.TestCase):
    def test_merge_and_round_trip(self):
        for comp in ("gz", "xz"):
            old = read_db_raw(tar_db([pkg("a", "1-1"), pkg("b", "1-1")], comp, files=True))
            new = read_db_raw(tar_db([pkg("a", "2-1"), pkg("b", "2-1"), pkg("c", "1-1")], comp, files=True))
            m = merge_raw({"world": old}, {"world": new}, {"a": "new", "b": "old", "c": "new"})
            data = write_db(m["world"], comp)
            back = read_db(data)
            self.assertEqual({n: f["VERSION"][0] for n, f in back.items()}, {"a": "2-1", "b": "1-1", "c": "1-1"})
            names = tarfile.open(fileobj=io.BytesIO(data), mode="r:*").getnames()
            self.assertIn("b-1-1/files", names)
            self.assertIn("a-2-1/desc", names)


if __name__ == "__main__":
    unittest.main()
