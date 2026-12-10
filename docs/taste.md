# Taste: the owner's editing choices as a dataset

Every choice on the review page is a pair a model can learn from: what the agent proposed (a cut,
a privacy flag, a clip, a chapter, a title, a thumbnail, a post...) with its time range, the
transcript around it and the agent's reason, and what the owner did with it (blur or keep, keep
or drop, picked, a comment, "bring it back"), plus what came of it (the agent's reply when a
comment is done, whether the decision is in the render).

## Where it lives

A Cloudflare D1 database in the owner's own Cloudflare account, written with `wrangler` and the
owner's existing sign-in. Only its name goes in `~/.config/studio/config.toml`; no id or token is
kept anywhere else, and nothing about it is in this repository.

```toml
taste_db = "studio-taste"                 # create it once: wrangler d1 create studio-taste
taste_wrangler = "/path/to/wrangler"      # only if wrangler isn't on PATH
```

With no `taste_db`, nothing is kept. D1's Time Travel (point-in-time restore) is the backup.

## Tables

| table | one row per | key columns |
|---|---|---|
| `videos` | work folder | `id` (the folder's name), `name`, `duration`, `cut_seconds` |
| `proposals` | thing the agent proposed | `kind`, `item` (the review page's id: `cut:0`, `flag:g…`, `clip:hook`, `chapter:3`, …), `t0`/`t1` (source seconds), `transcript` (words around it), `proposal` (JSON), `reason` |
| `decisions` | owner choice or comment | `proposal_id`, `source` (`review` or `comment`), `verdict` (`blur`, `keep`, `drop`, `picked`, `ok`, `fix`, `comment`, `bring_back`, …), `comment`, `video_t`, `status` |
| `outcomes` | result of a decision | `decision_id`, `result` (JSON: the agent's reply, or that it's in the render) |
| `meta` | setting | `schema_version` |

Ids are stable (the video plus the page's item id), so a re-render or a re-sync updates rows
instead of adding them. A comment taken back leaves the dataset too. The id is the work
folder's name, and numbered items (`cut:3`, `chapter:1`) follow the current plan: after a
re-plan, a numbered item is the new plan's, so keep one folder per video.

## When it's written

Automatically: the review server syncs a few seconds after a decision or a comment is saved (and
once when it starts), and `studio review --picked-up/--done/--remove` sync in the background. A
sync queues only the rows that changed (`<studio root>/_taste/queue.jsonl`, owner-only) and sends
them with one `wrangler d1 execute`. Offline or signed out, the queue waits for the next sync;
after a failure the automatic syncs wait a minute before trying again, and `studio taste status`
shows the failure. `--full` replaces only that folder's queued rows.

```sh
studio taste sync [WORKDIR] [--full]   # catch a work folder up (a backfill); --full resends every row
studio taste flush                     # send whatever is waiting
studio taste status
studio taste export [--out FILE]       # one query → chat fine-tuning JSONL
```

## Export

`studio taste export` runs one query against the database (each decision with its proposal,
video and outcome) and writes standard chat fine-tuning JSONL, one example per line:

```json
{"messages": [{"role": "system", "content": "You edit screen-recorded videos…"},
              {"role": "user", "content": "Proposal: clip\nAt: 0:20–0:40 (source)\nWhat I proposed: …\nWhy: …\nSaid around it: …"},
              {"role": "assistant", "content": "Verdict: drop\nComment: …"}]}
```

The file is written owner-only under `<studio root>/_taste/exports/` (or `--out`).

## Privacy

The dataset holds the owner's words and what was on their screen. It stays in their own account
and on their machine: never in a repository, a log line or anywhere public. Every text field (transcript
windows, reasons, titles, flags, comments, replies) is masked before it's queued: a term from the
private list becomes "[private term N]", and secrets, emails and ids become their kind; only the
span goes, so a comment keeps its meaning. Copying it anywhere else is the
owner's call.
