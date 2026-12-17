"""Synthetic Vids replies and request bodies, built from shapes seen on the wire. No captured data:
every id is a TEST_ placeholder, so this file passes the public-tree guard."""
from __future__ import annotations

import json


def _dumps(x) -> str:
    return json.dumps(x, separators=(",", ":"), ensure_ascii=False)


DOC = "TEST_DOC_0000000000000000000000000000"
DL = "https://contribution-rt.usercontent.google.com/download?c=TEST\\u0026filename="


def _bucket_row(bucket: int, limit: int, remaining: int, *, as_str: bool = True, reset: int = 1798790400) -> list:
    v = (lambda x: str(x)) if as_str else (lambda x: x)
    return [None, [v(limit), None, v(remaining), 1, None, None, [v(reset)], 0], v(limit - remaining), [9], 1, 26, bucket]


def quota_text(buckets: dict[int, tuple[int, int]], *, as_str: bool = True) -> str:
    """quotaSummary reply: bucket id -> (limit, remaining)."""
    return _dumps([_bucket_row(b, l, r, as_str=as_str) for b, (l, r) in buckets.items()])


def generate_text(clip_ids: list[str], *, width: int = 1080, height: int = 1920, bucket: int = 36,
                  limit: int = 500, remaining: int | None = 100) -> str:
    """generate reply with one video URL per clip id, plus the bucket's fresh reading (omit with remaining=None)."""
    clips = [[None] * 6 + [[None] * 4 + [[cid, "bard_storage", "temp_data", "lookup_temp_data",
                                         "@@" + cid + "@@", width, height, ["4", 1]]]] for cid in clip_ids]
    s = _dumps([[[[clips]]]] + ([[_bucket_row(bucket, limit, remaining)]] if remaining is not None else []))
    for cid in clip_ids:
        s = s.replace(f'"@@{cid}@@"', f'"{DL}{cid}.mp4"')
    return s


def media_text(urls: list[str]) -> str:
    """Audio results (narration / music): one `[null,"audio/wav",URL,...]` per URL, no quota reading."""
    return "[" + ",".join(f'[null,"audio/wav","{u}",["TEST_KEY","bard_storage"]]' for u in urls) + "]"


def image_text(name: str = "TEST_IMG", width: int = 768, height: int = 1376, remaining: int = 28) -> str:
    return ('[["k","https://lh7-us.googleusercontent.com/gg-dl/' + name + f'",{width},{height},"bard_storage",null,'
            '"/contrib","image/png"],' + _dumps([_bucket_row(39, 30, remaining)]) + "]")


def operation_text(name: str) -> str:
    """streamGenerate reply of an async job (talking avatar): an operation name to poll, and the avatar bucket."""
    return _dumps([[None, f"agency_session_id/{name}/operation_info/{name}_op"], [_bucket_row(3, 25, 24)]])


def ref_capture(marker: str, doc: str = DOC) -> list:
    """The 376 body the editor builds for a reference-image Omni request, with the typed `marker` in the prompt."""
    chip = [None, None, None, None, None, None, None, None, [None, None, None, "TEST_REFTOKEN", 1],
            None, None, None, None, "图片 1"]
    return [376, None,
            [9, None, None, None, "goog_100000000", None, "0", None,
             [None, None, None, [[[None] * 7 + [[None, None, [[doc, "application/vnd.google-apps.flix", None, None, 1]]]]]]],
             None, None, [24, 0], None, "zh_CN", None, None, None, None, None, 1, None, None, None, None, None,
             [[[None] * 7 + [["TEST_IMAGE_ID", [None] * 11 + [chip]]]]],
             None, None, None, None, None, None, None, None, "Etc/UTC", None, None, None, None, None, 0],
            [None, None, None, [[[None] * 7 + [[None, [None, None, "图片 1"], [None] * 7 + [["TEST_IMAGE_ID"]]]],
                                 [None, None, " "], [None, None, marker]]]],
            [None] * 15 + [[0, 12, None, 0, 2, None, None, None, 10]] + [None] * 39 + [[1]],
            [1, None, [[None, "1", 1189]]], 1]
