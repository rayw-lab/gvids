# film.yaml

One file says the whole film. `gvids film plan` reads it and prices it, `make` generates what it needs,
`sheet` shows it to you, `compose` renders it. Only `version`, `canvas` and `segments` are required; with
just those it is a plain extend chain (one continuous camera move, no narration or music).

A full, working example: [`examples/oil-rig/film.yaml`](../examples/oil-rig/film.yaml).

```yaml
version: 1
title: 钻井平台下面藏着什么？
canvas: {orientation: portrait, resolution: 1080p}
key_image: {prompt: "..."}             # or {file: my.png}
segments:
  - {prompt: "...", seconds: 10}
  - {prompt: "...", seconds: 10}
hold_end_s: 1
narration: {voice: Achernar, mode: joined, lines: ["...", "..."], at: null}
music: {prompt: "...", kind: clip, fit: stretch}
text:
  title: {lines: [钻井平台下面, 藏着什么？], highlight_line: 2, start: 0, end: 2.6}
  labels: [{text: 导管架, start: 3.6, end: 5.8}]
mix: {video_audio_lufs: -30, music_lufs: -26, voice_lufs: -16, master_lufs: -15}
```

Unknown fields and bad values are refused with their path (`segments[1].seconds: must be a whole number
3..15`), so a typo never silently changes the film.

## Fields

| Field | Default | Meaning |
|---|---|---|
| `version` | required | `1`, or `2` for a key image made in Google Flow (below). A v1 file runs exactly as before. |
| `title` | `""` | A name for the film; not drawn (that is `text.title`). |
| `canvas.orientation` | `portrait` | `portrait` (9:16) or `landscape` (16:9). Every clip must come back at this shape. |
| `canvas.resolution` | `1080p` | `1080p` or `720p`. |
| `key_image.prompt` | none | A first frame to generate (1 image from the quota). Segment 1 then uses it as its reference image. |
| `key_image.file` | none | Your own first frame instead (no image is generated). Relative to the yaml's folder. |
| `key_image.source` | `vids` | v2 only. `gflow`: make the key image in Google Flow with the free `nano3` model through the [gflow CLI](https://pypi.org/project/gflow-cli/) (0.119.0 or newer), not from the Vids image quota. Needs `prompt`. |
| `key_image.refs` | none | v2, `gflow` only. One or two local images Flow starts from (image to image). They are sent as JPEGs of at most 1600 px on the long side. |
| `key_image.profile` | none | v2, `gflow` only. The gflow profile to use; else gflow's own default. With several gflow profiles and no default chosen, gflow stops before sending (exit 2, nothing charged): set this, or run `gflow auth use <name>`. |
| `key_image.model` | `nano3` | v2, `gflow` only. Only `nano3` (0 credits). |
| `segments[].prompt` | required | What happens in this stretch. Segment 1 is text (or reference image) to video; every later segment extends the one before, so write them as one continuous move ("Continue the exact same camera move, no cut, ..."). |
| `segments[].seconds` | required | 3 to 15. Each segment adds this many seconds; a 3 x 10 s chain is a 30 s film. |
| `hold_end_s` | `0` | Hold the last frame this long (0 to 10 s), for the music to land. |
| `narration.lines` | required in `narration` | One sentence per line. |
| `narration.voice` | `Achernar` | A Gemini TTS voice. |
| `narration.mode` | `joined` | `joined`: one request for all lines, cut at the pauses (one submit). `per_line`: one request per line (each counts toward the hourly cap); use it when `joined` cannot find enough pauses. |
| `narration.at` | `null` | One start time (seconds) per line. Leave it empty until `gvids film sheet` suggests times in `sheet/narration.json`; `compose` refuses to run without it. |
| `music.prompt` | required in `music` | Say "instrumental, no vocals" for a bed under narration. |
| `music.kind` | `clip` | `clip` (30 s, music clips quota) or `song` (a full song, songs quota). |
| `music.fit` | `stretch` | Make the music the film's length: `stretch` (tempo change within 0.8-1.25x), `loop`, or `trim`. |
| `music.duck` | `false` | Lower the music under the narration. Off by default: at the default levels the music already sits 10 LU under the voice. |
| `text.font` | `null` | A .ttf/.otf/.ttc that covers your text; a relative path is read from the yaml's folder. Default: `GVIDS_FONT`, then PingFang, STHeiti, Hiragino Sans GB on macOS. |
| `text.title` | none | `lines`, `start`, `end` (default 0-2.6 s), `highlight_line` (1-based, drawn yellow), `cx`/`cy` (pixels; `cy` is the centre of the first line). |
| `text.labels[]` | none | `text`, `start`, `end`, optional `cx`/`cy` (pixels, centre of the label). Put a label where its object is on screen at that second: check `sheet/seconds.jpg`. |
| `mix.video_audio_lufs` | `-30` | The clips' own sound; `null` drops it. |
| `mix.music_lufs` / `voice_lufs` / `master_lufs` | `-26` / `-16` / `-15` | Levels in LUFS (-70..0). The master is normalised to `master_lufs`. |
| `mix.fx_lufs` | `-30` | v2 only. Where each sound effect sits (LUFS) before its own `gain_db`. |
| `sfx[].query` | required in `sfx` | v2 only. Words to search [Openverse](https://openverse.org) for (CC0 and CC BY sounds). |
| `sfx[].at` | required in `sfx` | Start time in the film, seconds. |
| `sfx[].seconds` | `2` | How long it plays (0.5 to 30); its leading silence is cut first. |
| `sfx[].gain_db` | `0` | Louder or quieter than `fx_lufs` (-20 to 12). |

## Files next to the yaml

Named after the yaml: `film.yaml` gives `film.lock.json`, `film.out/` and `film.out/film.mp4`; `rig.yaml`
gives `rig.lock.json`, `rig.out/` and so on.

| File | Written by | What it is |
|---|---|---|
| `film.lock.json` | `make`, after every step | What each step produced: its input key, file, sha256, length. Change a segment's prompt and `plan` marks that segment and every later one stale; everything before it is reused. |
| `film.out/` | `make` | The generated files. A file's name carries its input key, so a changed input never overwrites an old file. |
| `film.out/sheet/` | `sheet` | `seconds.jpg`, `seams.jpg`, `seams.json`, `narration.json`. |
| `film.timeline.json` | `compose` | The full compose timeline (`gvids compose` reads it too): edit it by hand for anything the yaml does not cover, then `gvids compose film.timeline.json -o out.mp4`. |
| `film.out/film.mp4` | `compose` | The film. |

## What `make` checks

Every clip must come back at the canvas size and at the chain's length so far plus its own seconds, within
0.2 s. If not, `make` stops with exit 62 `film.spec_mismatch` and sends nothing more. That clip was paid
for and stays in the ledger: rerunning the same input hands the same clip back instead of paying again,
so change that segment's prompt or seconds to move on.

An extend output holds the whole chain so far. The film takes only the new part of each segment, so every
second comes from the render that made it.

`seams.json` gives, for each seam, the mean difference between neighbouring frames (grey, quarter size,
0-255). A smooth seam reads like the rest of the clip (single digits for a slow move, 20s for a fast one);
a visible jump reads above 40 and is marked `spike: true`.

## The same film in another language

Copy the yaml and its lock under a new name (`film-en.yaml`, `film-en.lock.json`), then change only the
narration lines, the title and the label texts, and set `narration.at: null`. `film plan` then lists
narration as the only step left, with an empty budget: the picture, key image and music are reused and
narration is not metered. `make`, `sheet` (for the new line times) and `compose` as before; the outputs go
to `film-en.out/`.

## A key image from Google Flow (version 2)

```yaml
version: 2
key_image:
  source: gflow
  prompt: "..."
  refs: [sketch.jpg]        # optional, one or two
```

`film plan` lists the Flow image apart from the Vids budget (`flow.images`: it costs no credits but counts
toward Flow's daily image allowance). `film make` makes it first, before any Vids browser opens, and records
it in the lock like any key image; a rerun reuses it. gvids talks to Flow only by running `gflow` (or the
command in `GVIDS_GFLOW_CMD`) and reading its JSON; `gvids doctor` says whether a usable gflow is installed.

When gflow's outcome is not known (a timeout, an interrupted run, a result it asks you to check), the film
stops with exit 61 and the same image is not asked for again until you settle it: look in the output folder
(`<film>.out/flow/`) and in your Flow project, then `gvids jobs resolve ID --ok-file IMAGE` if it was made, or
`gvids jobs resolve ID --void` if not.

## Sound effects (version 2)

```yaml
version: 2
sfx:
  - {query: whoosh, at: 0.4, seconds: 1.5}
  - {query: underwater bubbles, at: 3, seconds: 3, gain_db: -3}
```

`film make` fetches each one from [Openverse](https://openverse.org) before any Vids step: it searches CC0
and CC BY audio, takes the shortest result at least `seconds` long (or the longest one if none is), downloads
it once and measures its loudness on the part the film uses. Nothing is spent from the Vids quota.
`compose` mixes them at a fixed gain, so the master still lands on `master_lufs`, and writes
`<film>.CREDITS.md` next to the film with the attribution line of every sound it mixed in (CC BY asks for
one; keep it with the film, for example in the video's description).

Openverse allows 10 searches a day without an account. Every query is cached under `$GVIDS_HOME/sfx/`, so a
query searched before costs nothing; `gvids sfx search "whoosh" --seconds 1.5` shows what a query would pick.
A sound that cannot be had (no searches left, nothing found, a failed download) is a warning, not an error:
the film is made without it, and the next `make` tries again.
