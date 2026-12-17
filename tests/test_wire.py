"""Request bodies and reply parsing, against synthetic shapes (tests/fixtures/synth.py)."""
from __future__ import annotations

import copy
import json
from importlib import resources
from pathlib import Path

import pytest

from check_public_tree import load_allow, scan
from fixtures import synth
from gvids import errors, wire

FEATURES = Path(str(resources.files("gvids.data").joinpath("features.json")))
TEMPLATES = Path(str(resources.files("gvids.data.templates")))
# Every kind ops.py sends; a new kind must get a features.json entry.
KINDS_USED = {"omni_t2v", "omni_i2v", "omni_edit", "omni_extend", "image", "music_clip", "music_song", "avatar",
              "narration"}


@pytest.mark.parametrize("as_str", [True, False])
def test_parse_quota_both_number_styles(as_str):
    q = wire.parse_quota(synth.quota_text({36: (500, 488)}, as_str=as_str))
    assert [(x.bucket, x.limit, x.remaining, x.used) for x in q] == [(36, 500, 488, 12)]
    assert q[0].name == "video_seconds" and q[0].resets_at == 1798790400


def test_parse_quota_five_buckets():
    q = wire.parse_quota(synth.quota_text({36: (500, 439), 39: (30, 29), 19: (50, 48), 20: (20, 20), 3: (25, 25)}))
    assert {x.name: x.remaining for x in q} == {"video_seconds": 439, "images": 29, "music_clips": 48,
                                                "music_songs": 20, "avatar_videos": 25}


def test_parse_generate_clip_and_fresh_quota():
    text = synth.generate_text(["TEST_CLIP_A"], remaining=485)
    clips = wire.parse_generate(text)
    assert clips[0].width == 1080 and clips[0].height == 1920
    assert "&filename=TEST_CLIP_A.mp4" in clips[0].url
    assert wire.parse_generate_quota(text)[0].remaining == 485


@pytest.mark.parametrize("orient,res,enum", [("landscape", "720p", 1), ("portrait", "720p", 2),
                                             ("landscape", "1080p", 5), ("portrait", "1080p", 6)])
def test_t2v_body_patches_only_known_fields(orient, res, enum):
    b = wire.omni_t2v_body("TEST_DOC", "hello", 7, orient, res)
    assert b[0] == 374 and b[4][15][4] == enum and b[4][15][8] == 7
    assert b[3][3][0][0][2] == "hello" and b[2][4].startswith("goog_")
    assert json.dumps(b).count("TEST_DOC") == 1 and "{{" not in json.dumps(b)


def test_bad_inputs_rejected_before_any_request():
    with pytest.raises(errors.GvidsError):
        wire.omni_t2v_body("D", "x", 16)
    with pytest.raises(errors.GvidsError):
        wire.omni_t2v_body("D", "x", 5, "square", "720p")


def test_parse_media_audio_image_video():
    a, = wire.parse_media(synth.media_text([synth.DL + "music.wav"]))
    assert a.mime == "audio/wav" and a.ext == "wav" and "&filename=" in a.url
    i, = wire.parse_media(synth.image_text("TEST_IMG"))
    assert (i.width, i.height, i.ext) == (768, 1376, "png") and i.url.endswith("/TEST_IMG=s0")
    v, = wire.parse_media(synth.generate_text(["TEST_V"]))
    assert (v.width, v.height, v.ext) == (1080, 1920, "mp4")


def test_parse_operation():
    assert wire.parse_operation(synth.operation_text("TEST_OP")).startswith("agency_session_id/TEST_OP/")
    assert wire.parse_operation("[]") is None


def test_music_and_narration_bodies():
    assert wire.music_body("calm piano")[0] == 233 and wire.music_body("x", full_song=True)[0] == 242
    n = wire.narration_body("你好", "Achernar")
    assert n[0] == 254 and n[3][2] == "你好" and n[4][25] == ["Achernar"]
    with pytest.raises(errors.GvidsError):
        wire.narration_body("  ")


def test_image_aspect_style_matches_capture():
    assert wire.image_body("D", "x")[4][0] is None
    assert wire.image_body("D", "x", "9:16", "vector")[4][0] == [8, None, None, 5]
    assert wire.image_body("D", "x", "1:1")[4][0] == [0, None, None, 1]
    assert wire.image_body("D", "x", style="background")[4][0] == [3, None, None, 2]


def test_omni_clip_bodies():
    e = wire.omni_clip_body("extend", "TEST_DOC", "TEST_CLIP", "keep going", 10.04, 10, "portrait", "1080p")
    assert e[0] == 378 and "TEST_CLIP" in json.dumps(e)
    d = wire.omni_clip_body("edit", "TEST_DOC", "TEST_CLIP", "frosty", 5.0, 5)
    assert d[0] == 377
    with pytest.raises(errors.GvidsError):
        wire.omni_clip_body("stretch", "D", "C", "x", 5, 5)


def test_ref_body_patches_prompt_seconds_and_aspect_only():
    ref = synth.ref_capture("GVIDSPROMPTSLOT")
    b = wire.omni_ref_body(ref, synth.DOC, "GVIDSPROMPTSLOT", "冰盖缓缓推近", 6, "landscape", "1080p")
    s = json.dumps(b, ensure_ascii=False)
    assert "GVIDSPROMPTSLOT" not in s and "冰盖缓缓推近" in s and "TEST_REFTOKEN" in s
    assert b[4][15][4] == 5 and b[4][15][8] == 6 and b[0] == 376
    assert b[2][4] != ref[2][4]
    a = copy.deepcopy(ref)
    a[2][4] = b[2][4]
    a[4][15] = b[4][15]
    assert json.dumps(a, ensure_ascii=False).replace("GVIDSPROMPTSLOT", "冰盖缓缓推近") == s


def test_ref_body_refuses_a_body_it_does_not_know():
    bad = synth.ref_capture("GVIDSPROMPTSLOT")
    bad[0] = 374
    with pytest.raises(errors.GvidsError) as e:
        wire.omni_ref_body(bad, synth.DOC, "GVIDSPROMPTSLOT", "x", 6)
    assert e.value.exit_code == 23
    with pytest.raises(errors.GvidsError):
        wire.omni_ref_body(synth.ref_capture("zzz"), synth.DOC, "GVIDSPROMPTSLOT", "x", 6)


def test_every_kind_used_by_ops_has_feature():
    assert KINDS_USED == {k for k in json.loads(FEATURES.read_text()) if not k.startswith("_")}


def test_bucket_keys_are_the_five():
    assert {f.bucket_key for f in wire.all_features() if f.bucket_key} == {
        "video_seconds", "images", "music_clips", "music_songs", "avatar_videos"}


def test_feature_lookup_and_meter():
    assert wire.feature("omni_extend").feature_id == 378
    assert wire.meter(205) == (1188, 39) and wire.meter(254) == (None, None)
    with pytest.raises(errors.GvidsError):
        wire.feature("teleport")


def test_templates_pass_public_scan():
    assert scan(list(TEMPLATES.glob("*.json")), load_allow()) == []


def test_template_missing_is_exit_60():
    with pytest.raises(errors.GvidsError) as e:
        wire.load_template("nope")
    assert e.value.exit_code == 60


def _flat(x):
    if isinstance(x, list):
        for i in x:
            yield from _flat(i)
    else:
        yield x


def test_image_body_sends_a_fresh_element_token_not_a_captured_one():
    # 0.1.0 shipped the capture doc's 14-character element state ("t") as if it were an editor constant.
    import re
    a, b = wire.image_body("DOC", "a cat"), wire.image_body("DOC", "a cat")
    ta = [x for x in _flat(a) if isinstance(x, str) and not x.startswith("goog_") and re.fullmatch(r"[A-Za-z0-9_-]{14}", x)]
    tb = [x for x in _flat(b) if isinstance(x, str) and not x.startswith("goog_") and re.fullmatch(r"[A-Za-z0-9_-]{14}", x)]
    assert len(ta) == len(tb) == 1 and ta != tb
    assert "2grxVb8" not in json.dumps(a)
    assert "{{" not in json.dumps(a)
