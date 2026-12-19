# Examples

`oil-rig/film.yaml` is a whole 31-second vertical explainer in one file: a key image, three 10-second
segments that each extend the last (one continuous camera move), eight lines of narration, a music clip,
a title and five labels. It spends 1 image, 30 video seconds and 1 music clip; narration is not metered.

```bash
gvids film plan oil-rig/film.yaml          # what it will spend and roughly how long; sends nothing
gvids film make oil-rig/film.yaml --yes    # every step in order; safe to rerun after a stop
gvids film sheet oil-rig/film.yaml         # look at oil-rig/film.out/sheet/*.jpg and narration.json
# move narration.at and the labels to fit your picture (the yaml holds the sample film's values), then:
gvids film compose oil-rig/film.yaml       # oil-rig/film.out/film.mp4, -15 LUFS
```

`make` writes `film.lock.json` next to the yaml after every step. Change one segment's prompt and `plan`
marks that segment and every later one stale; the rest is reused, never paid for twice.

`oil-rig-gflow/film.yaml` is the same film with its key image made in Google Flow (`version: 2`,
`key_image.source: gflow`): the free nano3 model through the gflow CLI, so it spends no Vids image. It also
adds two sound effects from Openverse (`sfx:`). See
[film.yaml](../docs/film-yaml.md#a-key-image-from-google-flow-version-2).

`templates/` holds prompt skeletons for two more films (a volcano, a metro station). They are not tested
against Vids; fill in the prompts and run `plan` first.

Only `version`, `canvas` and `segments` are required: a yaml with just those is a plain extend chain.
