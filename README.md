# gvids

[中文](README.zh-CN.md)

<p align="center"><img src="docs/img/oil-rig-sample.jpg" width="720"
  alt="Frames from the oil-rig sample: the Chinese cut on top, the English cut below"></p>

<p align="center">The 31-second sample made by <a href="examples/oil-rig/film.yaml"><code>examples/oil-rig/film.yaml</code></a>:
<a href="https://github.com/rayw-lab/gvids/releases/download/v0.1.0/oil-rig-zh.mp4">Chinese</a> ·
<a href="https://github.com/rayw-lab/gvids/releases/download/v0.1.0/oil-rig-en.mp4">English</a>.
The English cut reuses the same video and music; only the narration and the text were made again.</p>

**Make short explainer films with Google Vids from your terminal or your coding agent.** One yaml becomes a
narrated, scored, titled vertical video: clips that extend each other in one camera move, Gemini narration,
Lyria music, rendered locally with ffmpeg. Every spend is priced first, every charge is recorded, and an
interrupted run picks up where it stopped without paying twice.

```bash
uv tool install gvids-cli
gvids auth login          # sign in to your Google account in the Chrome window that opens
gvids doctor              # Python, Chrome, ffmpeg, a Chinese font, the sign-in
gvids narrate "Hello, this is my first narration." -o hello.wav   # Pro/Ultra do not meter narration
```

Needs a **Google AI Pro or Ultra** account, macOS, Google Chrome and ffmpeg. For a whole film, clone this
repository and start from the sample: `gvids film plan examples/oil-rig/film.yaml` (it prices the run and
spends nothing).

A first run, from an empty venv and an empty data folder to hearing the first narration, took **3 min 51 s**; 3 min 23 s of it was signing in. That account had already accepted the Vids terms, so a brand-new account will see one more Agree box. Once you are signed in, a desktop notification says so and the Chrome window closes by itself 60 s later; that minute is for a new account to click Agree. To go on sooner, close the window or press Enter in the terminal; `--close-after` changes the wait. (The 3 min 51 s was timed in 0.1.0, which waited for you to close the window yourself.)

## What it does

| | |
|---|---|
| A whole film from one file | `gvids film plan / make / sheet / compose film.yaml`: key image, extend chain, narration cut per line, music fitted to length, title and labels, -15 LUFS master. |
| Video clips | `gvids omni t2v` (text, or 1-3 reference images with `-i`), `omni extend` (continue a clip in one move), `omni edit` (change a clip by prompt). |
| Voice and music | `gvids narrate` (Gemini TTS; not metered on Pro/Ultra), `gvids music` (30 s clip or `--song`). |
| Talking avatars | `gvids avatar "你好，今天讲……"`: preset actors, lip-synced. **Chinese lines work.** |
| Flow key image, sound effects | In a version 2 `film.yaml`: `key_image.source: gflow` makes the first frame in Google Flow with the free `nano3` model (needs [gflow-cli](https://pypi.org/project/gflow-cli/) 0.119.0 or newer, signed in), and `sfx:` lays CC0 / CC BY sounds from Openverse, credited in `film.CREDITS.md`. Example: [`examples/oil-rig-gflow`](examples/oil-rig-gflow/film.yaml). |
| Images | `gvids image --aspect 9:16`. |
| Batches | `gvids batch list.jsonl --dry-run` prices the whole list; `--yes` runs it, resumable. |
| Local compositing | `gvids compose timeline.json`: no quota, no Google. |

## Built for agents

- `--json` on every command: one JSON object on stdout with `schema_version`; on failure an `error` code,
  `exit_code`, `charged` (`no` / `yes` / `unknown`) and a `next_action` to tell the user.
- Spending needs `--yes`. With `--json` and without it, a command answers exit 2 `spend.unconfirmed` with the
  budget and sends nothing, so an agent has to ask first.
- An outcome that is not known (exit 61) is never resent on its own: the ledger holds that input until
  `gvids jobs fetch` or `jobs resolve` settles it.
- `jobs resolve --void` on a Vids attempt needs its profile free: while any fetch or make holds that profile it
  answers exit 11 `profile.locked` and changes nothing. A fetch that finds its attempt settled meanwhile stops
  with `fetch.settled` and leaves that settlement as it is.
- Voiding an attempt that still holds a Google operation and was charged (or whose charge is not known yet) needs
  `--abandon-paid`: Google may still finish
  it, and sending the same input again pays again. `gvids jobs fetch` it first.
- A refused request cools the profile down (30 min, then 6 h); launches are spaced and capped per hour.
- [`AGENTS.md`](AGENTS.md) (Codex and others) and [`skills/gvids/SKILL.md`](skills/gvids/SKILL.md)
  (Claude Code) carry these rules.

## How it compares

As of December 2026, from each project's own README:

| | gvids | [vids-mcp](https://github.com/GTAI-1/vids-mcp) | [gflow-cli](https://github.com/ffroliva/gflow-cli) |
|---|---|---|---|
| Google product | Vids | Vids | Flow (Veo, Imagen) |
| Interface | CLI with `--json`, agent skill | MCP server | CLI, MCP |
| How it drives the service | reads the Vids editor in Chrome, sends each generation as one recorded request | clicks the editor's buttons in a Chrome window that stays open | Flow's requests plus the Flow web page |
| Whole film from one file | yes (`film.yaml`) | through conversation | no |
| Before spending | prices it; needs `--yes` | asks in the conversation | needs `--yes` |

## Install and first run

```bash
brew install ffmpeg                 # if you do not have it
uv tool install gvids-cli           # or: pipx install gvids-cli
gvids auth login                    # you sign in; gvids only opens the window and waits
gvids doctor                        # Python, Chrome, ffmpeg, a Chinese font, the sign-in
gvids narrate "Hello from gvids." -o hello.wav    # not metered on Pro/Ultra
```

Then a film. The examples are in this repository, not in the installed package, so clone it first:
`git clone https://github.com/rayw-lab/gvids && cd gvids`, copy `examples/oil-rig/film.yaml` to `film.yaml`,
run `gvids film plan film.yaml` to see what it costs (1 image, 30 video seconds, 1 music clip), and follow
[`examples/README.md`](examples/README.md). Every field is in
[`docs/film-yaml.md`](docs/film-yaml.md).

Data (sign-in profile, ledger, downloads) lives in `~/Library/Application Support/gvids`; set `GVIDS_HOME`
to put it elsewhere. Keep `gvids.db`: it is the record of what was charged.

## FAQ

**Does it work on a free Google account?** Not tested. Google's help pages describe a smaller free
allowance (60 seconds of video a month, 6 avatar videos, narration charged per use, no music); gvids is only
tested on Pro and Ultra.

**Will it spend my quota by itself?** No. Every spending command needs `--yes` or an interactive yes, and
`film plan` / `batch --dry-run` show the cost first.

**What is the sparkle in the corner?** Vids marks what it generates; gvids keeps the mark.

**Something broke.** `gvids doctor`, then open an issue with `gvids doctor --bundle report.zip` attached
(versions, checks and error codes only: no paths, prompts, addresses or links).

## License

MIT. Parts of the profile lease and file checks come from gflow-cli (MIT); see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). gvids is not affiliated with Google.
