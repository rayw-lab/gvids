"""Vids' own request shapes: template patching and response parsing. Part of the repair zone.

Everything here is pure (no browser), so it is unit-testable. Request skeletons live in
gvids/data/templates/, feature numbers and quota buckets in gvids/data/features.json. Signing and the
client key live in auth.py (frozen zone).
"""
from __future__ import annotations

import copy
import json
import random
import secrets
import string
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources

from . import errors

ORIGIN = "https://docs.google.com"
# The Vids home page carries its web client's API key as this JSON field (auth.client_key falls back to it).
CLIENT_KEY_FIELD = "espresso_api_key"
GENAI = "https://appsgenaiserver-pa.clients6.google.com/v1/genai"
GENAI_OPS = "https://appsgenaiserver-pa.clients6.google.com/v1/operations"
# config[15][4] in the Omni request: (orientation, resolution) -> enum. Captured: 1, 2, 5, 6.
ASPECT = {("landscape", "720p"): 1, ("portrait", "720p"): 2, ("landscape", "1080p"): 5, ("portrait", "1080p"): 6}
SIZE = {1: (1280, 720), 2: (720, 1280), 5: (1920, 1080), 6: (1080, 1920)}



@dataclass(frozen=True)
class Feature:
    kind: str
    feature_id: int
    quota_tag: int | None
    bucket_id: int | None
    bucket_key: str | None
    unit: str
    cost_rule: str


@lru_cache(maxsize=1)
def _features() -> dict[str, Feature]:
    raw = json.loads(resources.files("gvids.data").joinpath("features.json").read_text())
    return {k: Feature(kind=k, **v) for k, v in raw.items() if not k.startswith("_")}


def feature(kind: str) -> Feature:
    f = _features().get(kind)
    if f is None:
        raise errors.usage(f"unknown kind {kind!r}; known: {', '.join(_features())}")
    return f


def all_features() -> list[Feature]:
    return list(_features().values())


def bucket_names() -> dict[int, str]:
    return {f.bucket_id: f.bucket_key for f in all_features() if f.bucket_id is not None}


def meter(feature_id: int) -> tuple[int | None, int | None]:
    """(quota tag, bucket id) for a feature number; (None, None) for unmetered ones."""
    for f in all_features():
        if f.feature_id == feature_id and f.bucket_id is not None:
            return f.quota_tag, f.bucket_id
    return None, None


_URL_RE = re.compile(r'(https://contribution-rt\.usercontent\.google\.com/download\?[^"]+)",(\d+),(\d+)')


def load_template(name: str) -> dict:
    try:
        return json.loads(resources.files("gvids.data.templates").joinpath(f"{name}.json").read_text())
    except FileNotFoundError as e:
        raise errors.template_missing(name) from e


def _fill(x, values: dict):
    if isinstance(x, list):
        return [_fill(i, values) for i in x]
    if isinstance(x, str) and x.startswith("{{") and x.endswith("}}"):
        key = x[2:-2]
        if key not in values:
            raise errors.usage(f"template placeholder {key} has no value")
        return values[key]
    return x


def goog_id() -> str:
    return f"goog_{random.randint(10**8, 2 * 10**9)}"


_TOKEN_CHARS = string.ascii_letters + string.digits + "_-"


def element_token() -> str:
    """A fresh value for the image body's element-state slot (14 url-safe characters, the shape the editor
    sends). Vids does not check it; a random one keeps any captured document's value out of requests."""
    return "".join(secrets.choice(_TOKEN_CHARS) for _ in range(14))


def omni_t2v_body(doc_id: str, prompt: str, seconds: int, orientation: str = "landscape",
                  resolution: str = "720p") -> list:
    if not 3 <= seconds <= 15:
        raise errors.usage("seconds must be 3..15")
    key = (orientation, resolution)
    if key not in ASPECT:
        raise errors.usage(f"unsupported orientation/resolution {key}")
    t = load_template("omni_t2v")
    return _fill(copy.deepcopy(t["body"]), {"DOC": doc_id, "GOOG": goog_id(), "PROMPT": prompt,
                                            "ASPECT": ASPECT[key], "SECONDS": seconds})


def omni_ref_body(captured: list, doc_id: str, marker: str, prompt: str, seconds: int,
                  orientation: str = "landscape", resolution: str = "720p") -> list:
    """Patch an Omni reference-image (376) body the editor built: the typed marker becomes the prompt,
    a fresh goog id, and our seconds / aspect in [4][15]. The image refs stay exactly as the editor made them."""
    if not 3 <= seconds <= 15:
        raise errors.usage("seconds must be 3..15")
    key = (orientation, resolution)
    if key not in ASPECT:
        raise errors.usage(f"unsupported orientation/resolution {key}")
    if not prompt.strip():
        raise errors.usage("prompt is required")
    b = copy.deepcopy(captured)
    hits = [0]

    def put(x):
        if isinstance(x, list):
            return [put(i) for i in x]
        if isinstance(x, str) and marker in x:
            hits[0] += 1
            return prompt if x.strip() == marker else x.replace(marker, prompt)
        return x
    b = put(b)
    try:
        ok = (b[0] == feature("omni_i2v").feature_id and hits[0] >= 1 and doc_id in json.dumps(b[2])
              and isinstance(b[4][15], list) and b[4][15][:2] == [0, 12] and len(b[4][15]) == 9)
    except (IndexError, TypeError):
        ok = False
    if not ok:
        raise errors.wire_shape("the editor's reference-image request is not the captured 376 shape", got=b)
    b[2][4] = goog_id()
    b[4][15][4] = ASPECT[key]
    b[4][15][8] = seconds
    return b


def omni_clip_body(mode: str, doc_id: str, clip_id: str, prompt: str, src_seconds: float, seconds: int,
                   orientation: str = "landscape", resolution: str = "720p") -> list:
    """Omni modify (377) or extend (378) a clip already on the doc's timeline, by its Drive file id."""
    if mode not in ("edit", "extend"):
        raise errors.usage("mode is edit or extend")
    if not 3 <= seconds <= 15:
        raise errors.usage("seconds must be 3..15")
    key = (orientation, resolution)
    if key not in ASPECT:
        raise errors.usage(f"unsupported orientation/resolution {key}")
    if not prompt.strip() or not clip_id:
        raise errors.usage("prompt and clip are required")
    t = load_template("omni_edit" if mode == "edit" else "omni_extend")
    whole = int(src_seconds)
    return _fill(copy.deepcopy(t["body"]), {"DOC": doc_id, "CLIP": clip_id, "GOOG": goog_id(), "PROMPT": prompt,
                                            "ASPECT": ASPECT[key], "SECONDS": seconds, "SRC_S": whole,
                                            "SRC_NS": int(round((src_seconds - whole) * 1e9))})


# Gemini TTS voice names. The Vids UI shows its own names (default "Nyla" sends "Achernar").
VOICE_DEFAULT = "Achernar"


def narration_body(text: str, voice: str = VOICE_DEFAULT, for_avatar: bool = False) -> list:
    """for_avatar: the avatar panel's preview form ([voice, 1], answered as audio/mpeg)."""
    if not text.strip():
        raise errors.usage("narration text is empty")
    t = load_template("narration")
    body = _fill(copy.deepcopy(t["body"]), {"GOOG": goog_id(), "TEXT": text, "VOICE": voice})
    if for_avatar:
        body[4][25] = [voice.lower(), 1]
    return body


# Talking-avatar catalog (Vids 「头像」 dialog). Voice names are known for two of them; any
# Gemini TTS voice can be paired with any actor.
AVATARS_124 = {"圣诞老人": {"actor": "actor54", "group": "festive"}, "圣诞夫人": {"actor": "actor55", "group": "festive"}, "驯鹿": {"actor": "actor56", "group": "festive"}, "雪人": {"actor": "actor57", "group": "festive"}, "jingle": {"actor": "actor58", "group": "festive"}, "trixie": {"actor": "actor59", "group": "festive"}, "finley": {"actor": "actor28", "group": "realistic"}, "sebastian": {"actor": "actor38", "group": "realistic"}, "mia": {"actor": "actor51", "group": "realistic"}, "levi": {"actor": "actor46", "group": "realistic"}, "eleanor": {"actor": "actor35", "group": "realistic"}, "william": {"actor": "actor48", "group": "realistic"}, "sofia": {"actor": "actor24", "group": "realistic"}, "jamal": {"actor": "actor53", "group": "realistic"}, "charlie": {"actor": "actor26", "group": "realistic"}, "oliver": {"actor": "actor50", "group": "realistic"}, "justice": {"actor": "actor52", "group": "realistic"}, "jack": {"actor": "actor25", "group": "realistic"}, "morgan": {"actor": "actor27", "group": "realistic"}, "theodore": {"actor": "actor42", "group": "cartoon3d"}, "scarlett": {"actor": "actor31", "group": "cartoon3d"}, "winoa": {"actor": "actor43", "group": "cartoon3d"}, "reynold": {"actor": "actor32", "group": "cartoon3d"}, "avery": {"actor": "actor29", "group": "cartoon3d"}, "henry": {"actor": "actor47", "group": "cartoon3d"}, "harper": {"actor": "actor33", "group": "cartoon3d"}, "benjamin": {"actor": "actor30", "group": "cartoon3d"}, "evelyn": {"actor": "actor44", "group": "cartoon3d"}, "amelia": {"actor": "actor36", "group": "cartoon2d"}, "elijah": {"actor": "actor34", "group": "cartoon2d"}, "liam": {"actor": "actor49", "group": "cartoon2d"}, "lux": {"actor": "actor39", "group": "cartoon2d"}, "river": {"actor": "actor41", "group": "cartoon2d"}, "martin": {"actor": "actor45", "group": "cartoon2d"}, "smith": {"actor": "actor40", "group": "cartoon2d"}, "joseph": {"actor": "actor37", "group": "cartoon2d"}}
AVATAR_VOICE = {"jingle": "puck", "finley": "achernar"}


def avatar_body(doc_id: str, audio_key: str, audio_mime: str, actor: str) -> list:
    t = load_template("avatar_talk")
    return _fill(copy.deepcopy(t["body"]), {"DOC": doc_id, "GOOG": goog_id(), "AUDIO": audio_key, "MIME": audio_mime,
                                            "ACTOR": actor})


_AUDIO_REF = re.compile(r'\[null,"(audio/[a-z0-9.+-]+)","https://contribution-rt\.usercontent\.google\.com/download\?[^"]+",'
                        r'\["([0-9a-f]{32,})","bard_storage"')


_OPERATION = re.compile(r'"(agency_session_id/[A-Za-z0-9_-]+/operation_info/[A-Za-z0-9_-]+)"')


def parse_operation(text: str) -> str | None:
    """Long-running generations (talking avatar) answer with an operation name to poll, not media."""
    m = _OPERATION.search(text)
    return m.group(1) if m else None


def parse_audio_ref(text: str) -> tuple[str, str] | None:
    """(temp blob key, mime) of the first audio result: what a talking-avatar request points at."""
    m = _AUDIO_REF.search(text)
    return (m.group(2), m.group(1)) if m else None


def music_body(prompt: str, full_song: bool = False) -> list:
    if not prompt.strip():
        raise errors.usage("music prompt is empty")
    t = load_template("music")
    fid = feature("music_song" if full_song else "music_clip").feature_id
    return _fill(copy.deepcopy(t["body"]), {"FEATURE": fid, "GOOG": goog_id(), "PROMPT": prompt})


# body[4][0] = [style, null, null, aspect]; captured from the editor. Absent = Vids picks (seen 1248x832).
IMAGE_ASPECT = {"1:1": 1, "16:9": 2, "9:16": 5}
IMAGE_STYLE = {"none": 0, "photo": 1, "background": 3, "vector": 8}


def image_body(doc_id: str, prompt: str, aspect: str | None = None, style: str | None = None) -> list:
    t = load_template("image")
    body = _fill(copy.deepcopy(t["body"]), {"DOC": doc_id, "GOOG": goog_id(), "PROMPT": prompt,
                                           "ELEMENT_TOKEN": element_token()})
    if aspect or style:
        if aspect and aspect not in IMAGE_ASPECT:
            raise errors.usage(f"aspect must be one of {', '.join(IMAGE_ASPECT)}")
        if style and style not in IMAGE_STYLE:
            raise errors.usage(f"style must be one of {', '.join(IMAGE_STYLE)}")
        # Picking only a style in the UI sends the panel's default aspect, 16:9.
        body[4][0] = [IMAGE_STYLE[style or "none"], None, None, IMAGE_ASPECT[aspect or "16:9"]]
    return body


def quota_body(feature_id: int, tag: int | None = 1189) -> list:
    return [None, 1, [9], feature_id, None, [[None, "1", tag]]]


@dataclass
class Quota:
    bucket: int
    name: str
    limit: int
    remaining: int
    used: int
    unlimited: bool
    resets_at: int | None

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def _quota_rows(x, out: list) -> None:
    """Find `[null,[limit,null,remaining,kind,null,null,[reset],0],used,[9],1,26,bucket]` anywhere."""
    if not isinstance(x, list):
        return
    if (len(x) >= 7 and x[0] is None and isinstance(x[1], list) and len(x[1]) >= 3
            and isinstance(x[3], list) and x[3][:1] == [9] and isinstance(x[6], (int, str))):
        out.append(x)
        return
    for i in x:
        _quota_rows(i, out)


def loads_any(text: str):
    """One JSON value, an XSSI-prefixed one, or a stream of JSON values (streamGenerate) as a list."""
    s = text.strip()
    if s.startswith(")]}'"):
        s = s[4:].lstrip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        dec, i, out = json.JSONDecoder(), 0, []
        while i < len(s):
            while i < len(s) and s[i] in " \r\n\t,":
                i += 1
            if i >= len(s):
                break
            v, i = dec.raw_decode(s, i)
            out.append(v)
        return out


def parse_quota(text: str) -> list[Quota]:
    """Numbers arrive as strings or ints (`"500"` in generate replies, ints in quotaSummary)."""
    rows: list = []
    _quota_rows(loads_any(text), rows)
    out = []
    for row in rows:
        try:
            info, used, bucket = row[1], row[2], int(row[6])
            reset = info[6][0] if len(info) > 6 and info[6] else None
            limit = int(info[0])
            out.append(Quota(bucket=bucket, name=bucket_names().get(bucket, f"bucket_{bucket}"), limit=limit,
                             remaining=int(info[2] or 0), used=int(used or 0), unlimited=limit >= 999999,
                             resets_at=int(reset) if reset else None))
        except (IndexError, TypeError, ValueError):
            continue
    return out


@dataclass
class Clip:
    url: str
    width: int
    height: int


def parse_generate(text: str) -> list[Clip]:
    return [Clip(m.group(1).encode().decode("unicode_escape"), int(m.group(2)), int(m.group(3))) for m in _URL_RE.finditer(text)]


def parse_generate_quota(text: str) -> list[Quota]:
    """The generate reply carries the bucket's fresh reading in the quotaSummary shape."""
    return parse_quota(text)


_MEDIA_URL = re.compile(r'"(https://(?:contribution-rt\.usercontent\.google\.com/download\?|'
                        r'lh\d+-us\.googleusercontent\.com/gg-dl/)[^"]+)"')
_MIME = re.compile(r'"((?:audio|video|image)/[a-z0-9.+-]+)"')


@dataclass
class Media:
    url: str
    mime: str | None
    width: int | None
    height: int | None

    @property
    def ext(self) -> str:
        m = self.mime or ""
        return {"audio/wav": "wav", "audio/x-wav": "wav", "image/png": "png", "image/jpeg": "jpg"}.get(
            m, "mp4" if m.startswith("video/") or "contribution-rt" in self.url and not m else m.split("/")[-1] or "bin")


def parse_media(text: str) -> list[Media]:
    """Every downloadable result in a generate reply, first occurrence of each URL, in order.

    Seen shapes: video `"URL",w,h`; image `"URL",w,h,"bard_storage",null,"/contrib…","image/png"`;
    audio `[null,"audio/wav","URL",…]`. Image URLs (gg-dl) serve a thumbnail unless `=s0` is added.
    """
    out: list[Media] = []
    seen: set[str] = set()
    for m in _MEDIA_URL.finditer(text):
        raw = m.group(1)
        url = raw.encode().decode("unicode_escape")
        if url in seen:
            continue
        seen.add(url)
        after = text[m.end():m.end() + 400]
        before = text[max(0, m.start() - 40):m.start()]
        dims = re.match(r",(\d+),(\d+)", after)
        mime = _MIME.search(before) or _MIME.search(after[:300])
        if "/gg-dl/" in url and not re.search(r"=[sdw]\d*", url.rsplit("/", 1)[-1]):
            url += "=s0"
        out.append(Media(url, mime.group(1) if mime else None,
                         int(dims.group(1)) if dims else None, int(dims.group(2)) if dims else None))
    return out
