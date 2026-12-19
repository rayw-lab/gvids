# gvids: rules for coding agents (Codex, Claude Code and others)

`gvids` drives the user's own Google Vids account. Every generation draws on their monthly quota, so the
rules below are not optional.

## Money rules

1. **Show the cost and get a yes before any spend.** For a film run `gvids --json film plan FILM.yaml` and
   tell the user the `budget` (for example "1 image, 30 video seconds, 1 music clip") and `est_minutes`.
   For single commands add `--dry-run` where it exists (`batch`, `compose`), or run without `--yes`
   first: with `--json` that answers exit 2 `spend.unconfirmed` and `detail.budget`, sending nothing.
   Only after the user agrees, rerun with `--yes`. Never add `--yes` on your own.
2. **Exit 61 (outcome unknown): never resend.** The request may have been charged. Run `gvids quota` to
   see whether the bucket moved and `gvids jobs list` for the attempt, then `gvids jobs fetch <id>` (picks
   the result up, sends nothing) or, if it truly produced nothing, `gvids jobs resolve <id> --void`; a
   charged (or not yet known) attempt that still holds a Google operation also needs `--abandon-paid`. Ask the user before
   `resolve`.
3. **Exit 10 (refused, cooling down): stop.** Google turned a request down; the profile is cooling for
   30 min (6 h if it happens again). Tell the user `next_action`; do not switch profiles to get around
   it and do not `cooling --clear` unless the user asks.
4. **Every error carries `next_action`. Pass it to the user as it is.** `auth.signed_out` means the user
   has to run `gvids auth login` and sign in themselves; you cannot do it for them.
5. Narration is not metered on Pro/Ultra; video seconds, images, music and avatars are.

## Which command

| The user wants | Command |
|---|---|
| a whole short film (clips + narration + music + titles) | `gvids film plan / make / sheet / compose FILM.yaml` |
| one video clip from text (or 1-3 reference images) | `gvids omni t2v PROMPT -s SECONDS [--image IMG]` |
| to continue a clip in one camera move | `gvids omni extend CLIP PROMPT -s SECONDS` |
| to change a clip by prompt | `gvids omni edit CLIP PROMPT` |
| narration to a WAV | `gvids narrate TEXT` or `--from-file LINES.txt --split DIR` |
| music | `gvids music PROMPT` (30 s clip) or `--song` |
| a still | `gvids image PROMPT --aspect 9:16` |
| a talking avatar (Chinese lines work) | `gvids avatar TEXT -a ACTOR` (`gvids avatars` lists actors) |
| many generations from a list | `gvids batch MANIFEST.jsonl --dry-run`, then `--yes` |
| what is left this month | `gvids quota` |
| something is wrong | `gvids doctor`, then `gvids doctor --bundle report.zip` for an issue |

Always pass `--json` and read the one JSON object on stdout.

## A film in six steps

1. **Write `FILM.yaml`** (fields: `docs/film-yaml.md`; a full example: `examples/oil-rig/film.yaml`).
   A key image prompt, segments of 3-15 s that each continue the last in one camera move, narration
   lines, a music prompt, a title and labels. Leave `narration.at` empty.
2. **`gvids --json film plan FILM.yaml`**: report the budget and time, wait for the user's yes. If
   `profile.signed_in` is false, say so in the same message: the user runs `gvids auth login` first.
3. **`gvids --json film make FILM.yaml --yes`**: makes every step in order and writes `FILM.lock.json`
   after each. Safe to rerun after a stop: finished steps are reused, never paid for twice. Exit 62
   `film.spec_mismatch` means a clip came back the wrong size or length: show the user the file, change
   that segment's prompt or seconds, plan again.
4. **`gvids --json film sheet FILM.yaml`**: then look at `FILM.out/sheet/seconds.jpg` (a frame a second) and
   `sheet/seams.jpg`; read `sheet/seams.json` (any `spike: true` is a visible jump at a seam) and
   `sheet/narration.json` (each line's length and a suggested start time).
5. **Fill `narration.at` and move labels by what the sheet shows.** Labels name what is on screen at
   that second; put each one where its object is. Do not copy times from another film.
6. **`gvids --json film compose FILM.yaml`**: renders `FILM.out/FILM.mp4` at -15 LUFS. No quota. Look
   at the result before calling it done.

A yaml with only `version`, `canvas` and `segments` is a plain extend chain.

## Setup

```bash
uv tool install gvids-cli      # or: pipx install gvids-cli
gvids auth login               # the user signs in in the Chrome window that opens
gvids doctor
```

Data lives in `~/Library/Application Support/gvids` (`GVIDS_HOME` overrides it). The ledger there
(`gvids.db`) records every charge; never delete it.

## Working on this repository

- Tests: `uv pip install -e '.[dev]'` then `pytest -q` (offline; nothing reaches Google).
- `python scripts/check_public_tree.py --files-from public-files.txt` must report 0 hits before a commit.
- `gvids/auth.py` and the ledger/admission code are the money paths: change them only with a test that
  shows the failure first. `gvids/wire.py`, `gvids/locales.py` and `gvids/data/` are the repair zone for when Vids changes
  its requests or its page; see CONTRIBUTING.md.
