# OpenCode Usage Dashboard

A single-file, dependency-free Python dashboard that reads
[OpenCode](https://opencode.ai)'s local SQLite database
(`~/.local/share/opencode/opencode.db`) and visualizes your LLM token usage over
time.

No build step, no `pip install` — it only uses the Python standard library.

## Features

- **KPI cards** — active sessions, total tokens, input / output / reasoning /
  cache, and recorded cost for the selected window.
- **Stacked bar chart** — every bar is split into four segments (bottom → top):
  **Cache** (read + write), **Input**, **Reasoning**, **Output**.
- **Time ranges** — Day / Week / Month, with a paged navigator anchored to
  *Today* (the right edge is always the current date).
- **Click a bar** to drill into that day/week/month: agent & model donuts plus a
  per-session table of exactly the tokens **consumed in that range**.
- **Per-day attribution** — usage is bucketed by the day each message's tokens
  were *completed*, so a multi-day conversation is split across the days it
  actually ran (not lumped into its creation date).

## Usage

```bash
# serve locally and open the browser (default http://127.0.0.1:8377)
python3 opencode_usage_dashboard.py

# choose a port
python3 opencode_usage_dashboard.py --port 9000

# write a standalone HTML file instead of serving
python3 opencode_usage_dashboard.py --static /tmp/dash.html

# use a different database
python3 opencode_usage_dashboard.py --db /path/to/opencode.db
```

Arguments:

| Flag            | Description                                   |
| --------------- | --------------------------------------------- |
| `--port N`      | Port to serve on (default `8377`).            |
| `--db PATH`     | Path to the SQLite DB (default `~/.local/share/opencode/opencode.db`). |
| `--no-browser`  | Don't auto-open the browser.                  |
| `--static FILE` | Write a standalone HTML file and exit.        |

## How the numbers are computed

Each assistant/compaction **message** in OpenCode carries its own timestamp and
token counts. This dashboard treats each message as one usage event and buckets
it into the day / week / month its **completion** time falls in. So a long,
agentic session that spans several days contributes its tokens to *each* day it
was active, and the detail panel shows exactly what was consumed inside the
selected range.

Token categories (per message):

- **input** — non-cached prompt tokens sent to the model.
- **output** — tokens the model generated.
- **reasoning** — hidden "thinking" tokens (reasoning models).
- **cache** — `cache.read` (served from the prompt cache) + `cache.write`
  (stored into the cache). These are kept separate from `input`.

> **Note on cache data.** Some provider backends stop reporting cached-token
> counts (the field is still present but recorded as `0`), so the green Cache
> segment may only be populated for older data depending on your provider. The
> Cost KPI uses the authoritative session-level total, because per-message cost
> is frequently recorded as `0` by local/free providers.

## Data source

Reads, in priority order:

1. `session_v2` + `session_message` (the current OpenCode v2 stores) — full
   per-message, per-day attribution.
2. Falls back to the `session` table if `session_v2`/`session_message` are not
   present (whole-session attribution by creation date).

The database is opened **read-only**; this tool never writes to it.

## Privacy

Everything runs locally against your own database. Nothing is sent anywhere.
The `--static` output is a self-contained HTML file with the data embedded —
don't share it if the session titles in it are sensitive.

## License

[MIT](LICENSE).
