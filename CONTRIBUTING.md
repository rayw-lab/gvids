# Contributing

## Develop

```bash
git clone https://github.com/rayw-lab/gvids && cd gvids
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest -q                  # offline: a fake session, lavfi media, nothing reaches Google
```

Tests that need a signed-in account are marked `live` and skipped by default
(`pytest -m live` runs them on your own profile and spends your own quota).

## Before a commit

```bash
.venv/bin/python scripts/check_public_tree.py --files-from public-files.txt   # must print 0 hits
gitleaks detect --no-git --source .                                           # if you have it
```

The tree check refuses e-mail addresses, home paths, long opaque ids, signed links, cookie values and
features that stay out of this tool. If it flags something that is fine (a test constant, say), rename it
to something obviously fake (`TEST_...`) rather than adding an exception.

## Where things live

| Path | What | Changing it |
|---|---|---|
| `gvids/auth.py` | sign-in headers, the client key read from the page | money path: a failing test first |
| `gvids/store.py`, `admission.py`, `ops.py` | the ledger, cooldowns and spacing, the generate/download flow | money path: a failing test first |
| `gvids/session.py` | the browser: sign-in, the editor, uploads, downloads | |
| `gvids/wire.py`, `gvids/locales.py`, `gvids/data/` | request bodies, feature ids, quota buckets, the editor's control names: what Vids expects | **repair zone** |
| `gvids/drift.py` | drift files and repair briefs | |
| `gvids/compose/` | local ffmpeg compositing | |
| `gvids/film/` | film.yaml, plan, make, sheet, timeline | |

## When Vids changes (the repair zone)

Vids is a web app that changes without notice: a button gets a new name, a request grows a field, a feature
gets a new number. gvids keeps everything that depends on those details in a few data-like files, so a
repair is small, reviewable, and cannot touch the code that spends money.

| Zone | Files | A `repair` PR may change them |
|---|---|---|
| repair zone | `gvids/data/**` (request templates, `features.json`, `locales/*.json`), `gvids/wire.py`, `gvids/locales.py`, `tests/**` | yes |
| frozen | everything else, above all `gvids/auth.py`, `store.py`, `admission.py`, `session.py` (request interception and self-healing), `scripts/check_public_tree.py` | no: a normal PR with a normal review |

### How a repair goes

1. **Get the brief.** When a command meets a changed editor or a refused request shape, it exits 23
   (`ui.selector_drift`, `wire.rejected` or `wire.shape_changed`) and writes a drift file under `GVIDS_HOME/drift/`: the shape of
   what gvids expected and what came back, with every value replaced by its type (no prompts, ids, links or
   names). `gvids drift brief` turns the latest one into a repair brief: what happened, which file to fix,
   and the offline test to add. The drift file is safe to attach to an issue.
2. **Change the data.** A renamed control is one line in `gvids/data/locales/en.json` and
   `zh-Hans.json` (the role and the name, by action id; `exact`, `prefix` or `pattern`). A changed request
   is `gvids/wire.py` or a template in `gvids/data/templates/`; a renumbered feature or quota bucket is
   `gvids/data/features.json`.
3. **Add an offline replay test** that fails before your change and passes after: the new control name
   matched by `locales.match(action)`, or the new request body compared against a capture (synthesise the
   capture in `tests/fixtures/synth.py`; never commit a real one: it carries ids).
4. **Open the PR with the `repair` label.** CI then runs `scripts/check_repair_zone.py`, which fails if the
   diff touches anything outside the zone. You can run it yourself:
   `python scripts/check_repair_zone.py origin/main`.

If the fix really needs frozen code (a new kind of dialog, a new flow), open a normal PR and say why.
