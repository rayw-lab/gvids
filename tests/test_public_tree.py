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
