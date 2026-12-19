"""The public-tree guard. Every sample that would match is written as a concatenation."""
from __future__ import annotations

import hashlib

from check_public_tree import listed_files, load_allow, scan


def w(tmp_path, text: str):
    f = tmp_path / "sample.txt"
    f.write_text(text)
    return f


def rules(f, allow=frozenset()):
    return {x.rule for x in scan([f], set(allow))}


def test_flags_email(tmp_path):
    assert rules(w(tmp_path, "a" + "@b.com")) == {"email"}


def test_allows_noreply(tmp_path):
    assert rules(w(tmp_path, "123+ray" + "@users.noreply.github.com")) == set()


def test_flags_home_path(tmp_path):
    assert rules(w(tmp_path, "/" + "Users/someone/x")) == {"home_path"}


def test_flags_linux_home(tmp_path):
    assert rules(w(tmp_path, "cd /" + "home/runner/x")) == {"home_path"}


def test_tilde_paths_pass(tmp_path):
    assert rules(w(tmp_path, "~/Library/Application Support/gvids")) == set()


def test_flags_long_id(tmp_path):
    assert rules(w(tmp_path, '"Ab3' + "x" * 27 + '"')) == {"long_id"}


def test_flags_long_id_inside_url(tmp_path):
    assert rules(w(tmp_path, "https://docs.google.com/videos/d/1SJ2" + "Ab" * 15 + "/edit")) == {"long_id"}


def test_ignores_identifiers_and_hex(tmp_path):
    assert rules(w(tmp_path, "def test_make_rerun_after_interrupt_does_not_resend():\n'" + "0a" * 32 + "'")) == set()


def test_wheel_record_digests_pass_but_not_elsewhere(tmp_path):
    digest = "VuI" + "x9Q" * 12 + "Ab1z"  # 43 chars, the shape of a base64url sha256
    assert len(digest) == 43
    assert rules(w(tmp_path, "gvids/cli.py,sha" + "256=" + digest + ",1234")) == set()
    assert rules(w(tmp_path, '"' + digest + '"')) == {"long_id"}
    assert rules(w(tmp_path, "x = 'sha" + "256=" + digest + "'")) == {"long_id"}  # only a RECORD line is exempt


def test_allows_test_prefixed_id(tmp_path):
    assert rules(w(tmp_path, '"TEST_' + "A" * 30 + '"')) == set()


def test_allowlisted_by_sha(tmp_path):
    tok = "Zz9" + "q" * 30
    f = w(tmp_path, f'"{tok}"')
    assert rules(f) == {"long_id"}
    assert rules(f, {hashlib.sha256(tok.encode()).hexdigest()}) == set()


def test_flags_forbidden_words(tmp_path):
    for s in ["import-" + "gflow", "mark_" + "box", "profile_" + "p" + "3", "-p " + "p" + "6", "import" + "_gflow", "de" + "logo", "def " + "clean(",
              "fl" + "eet status"]:
        assert "forbidden_word" in rules(w(tmp_path, s)), s


def test_flags_signed_url(tmp_path):
    assert "signed_url" in rules(w(tmp_path, "x?Exp" + "ires=1&" + "Signature=abc"))


def test_flags_cookie_value(tmp_path):
    assert "cookie_value" in rules(w(tmp_path, "SAP" + "ISID=abc123"))


def test_excerpt_is_masked(tmp_path):
    tok = "Ab3" + "x" * 27
    hit = scan([w(tmp_path, tok)], set())[0]
    assert tok not in hit.excerpt


def test_dev_tree_is_clean():
    assert scan(listed_files(), load_allow()) == []


def test_public_list_never_takes_the_local_package():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    assert not [f for f in listed_files(root / "public-files.txt") if "gvids/" + "local/" in f.as_posix() or "tests/" + "local/" in f.as_posix()]


def test_list_expansion_stays_in_one_folder(tmp_path):
    for rel in ("pkg/a.py", "pkg/sub/b.py", "data/x/y.json", "data/top.json", "pkg/__pycache__/a.pyc"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    (tmp_path / "list.txt").write_text("pkg/*.py\ndata/**/*  # a comment\n")
    got = sorted(f.relative_to(tmp_path).as_posix() for f in listed_files(tmp_path / "list.txt", tmp_path))
    assert got == ["data/top.json", "data/x/y.json", "pkg/a.py"]


def test_assembled_tree_has_no_maintainer_folder(tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    dest = tmp_path / "pub"
    r = subprocess.run([sys.executable, str(root / "scripts" / "assemble_public.py"), str(dest)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    got = {f.relative_to(dest).as_posix() for f in dest.rglob("*") if f.is_file()}
    assert "gvids/cli.py" in got and "gvids/data/features.json" in got and any(g.startswith("docs/") for g in got)
    assert not [g for g in got if g.startswith("gvids/" + "local/") or g.startswith("tests/" + "local/")]
    assert got == {f.relative_to(root).as_posix() for f in listed_files(root / "public-files.txt", root)}


def test_dist_check_rejects_kept_out_and_broken(tmp_path):
    import tarfile
    import zipfile
    from check_dist import main
    clean, dirty, broken = tmp_path / "c.whl", tmp_path / "d.tar.gz", tmp_path / "b.tar.gz"
    with zipfile.ZipFile(clean, "w") as z:
        z.writestr("gvids/locales.py", "x")
    src = tmp_path / "f.py"
    src.write_text("x")
    with tarfile.open(dirty, "w:gz") as t:
        t.add(src, "gvids_cli-0/" + "tests/" + "local/f.py")
    broken.write_bytes(b"not an archive")
    assert main([str(clean)]) == 0
    assert main([str(clean), str(dirty)]) == 1
    assert main([str(broken)]) == 2
    assert main([str(tmp_path / "missing.whl")]) == 2
    good = tmp_path / "g.tar.gz"
    with tarfile.open(good, "w:gz") as t:
        t.add(src, "gvids_cli-0/gvids/cli.py")
    raw = good.read_bytes()
    cut, flipped = tmp_path / "cut.tar.gz", tmp_path / "flip.tar.gz"
    cut.write_bytes(raw[:-8])
    flipped.write_bytes(raw[:-8] + bytes([raw[-8] ^ 1]) + raw[-7:])  # one bit of the gzip CRC
    assert main([str(good)]) == 0
    assert main([str(cut)]) == 2 and main([str(flipped)]) == 2
    dirs_only_whl, dirs_only_tgz = tmp_path / "e.whl", tmp_path / "e.tar.gz"
    with zipfile.ZipFile(dirs_only_whl, "w") as z:
        z.writestr("gvids/", "")
    sub = tmp_path / "sub"
    sub.mkdir()
    with tarfile.open(dirs_only_tgz, "w:gz") as t:
        t.add(sub, "gvids_cli-0/gvids", recursive=False)
    assert main([str(dirs_only_whl)]) == 2 and main([str(dirs_only_tgz)]) == 2
    bad_crc = tmp_path / "crc.whl"
    with zipfile.ZipFile(bad_crc, "w", compression=zipfile.ZIP_STORED) as z:
        z.writestr("gvids/cli.py", "hello world")
    b2 = bytearray(bad_crc.read_bytes())
    i = b2.find(b"hello world")
    b2[i] ^= 1
    bad_crc.write_bytes(bytes(b2))
    assert main([str(bad_crc)]) == 2
    local_dir_only = tmp_path / "ld.whl"
    with zipfile.ZipFile(local_dir_only, "w") as z:
        z.writestr("gvids/cli.py", "x")
        z.writestr("gvids/" + "local/", "")
    assert main([str(local_dir_only)]) == 1
    # a whole gzip around a tar whose second header is broken, or that lacks its end record
    import gzip
    import io
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for n in ("gvids_cli-0/gvids/cli.py", "gvids_cli-0/" + "gvids/" + "local/x.py"):
            t.add(src, n)
    tar = bytearray(buf.getvalue())
    second = tar.find(b"gvids_cli-0/gvids/local")
    tar[second + 148] ^= 0x01  # its header checksum
    bad_hdr, no_end = tmp_path / "h.tar.gz", tmp_path / "n.tar.gz"
    bad_hdr.write_bytes(gzip.compress(bytes(tar)))
    no_end.write_bytes(gzip.compress(buf.getvalue()[:1024]))  # first member only, end record gone
    assert main([str(bad_hdr)]) == 2 and main([str(no_end)]) == 2
    link_only = tmp_path / "l.whl"
    with zipfile.ZipFile(link_only, "w") as z:
        zi = zipfile.ZipInfo("gvids/cli.py")
        zi.external_attr = (0o120777) << 16  # a Unix symlink
        z.writestr(zi, "elsewhere")
    assert main([str(link_only)]) == 2
