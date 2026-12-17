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
| `version` | required | `1`. |
| `title` | `""` | A name for the film; not drawn (that is `text.title`). |
| `canvas.orientation` | `portrait` | `portrait` (9:16) or `landscape` (16:9). Every clip must come back at this shape. |
| `canvas.resolution` | `1080p` | `1080p` or `720p`. |
| `key_image.prompt` | none | A first frame to generate (1 image from the quota). Segment 1 then uses it as its reference image. |
| `key_image.file` | none | Your own first frame instead (no image is generated). Relative to the yaml's folder. |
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
