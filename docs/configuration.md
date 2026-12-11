# Configuration

Configuration lives in `~/.virtudoc/config.toml` and is optional — every
key has a default. CLI flags override config values where a flag exists.
Unknown keys produce a warning (typo protection) but do not stop the
program.

```toml
[db]
path = "~/.virtudoc/index.db"      # database location

[fetch]
branch = "main"                    # git branch for `fetch` (unset = repo default)
max_extract_bytes = 2147483648      # expanded archive size limit (2 GiB)
max_extract_files = 100000         # maximum number of files per archive

[chunk]
target_tokens = 600                # target chunk size
max_tokens = 1200                  # hard limit for a chunk
overlap_tokens = 60                # overlap between adjacent chunks

[index]
auto_refresh = true                # reindex a library when the source is newer

[search]
default_tokens = 5000              # output budget for search/get-library-docs
max_results = 20                   # max fragments per response
snippet_window_tokens = 400        # trim long chunks around query hits (0 = full chunks)

[coverage]
max_identifiers = 8                # max query identifiers checked per response

[notes]
max_tokens = 800                   # budget for the project notes block
pinned_max_tokens = 400            # budget for pinned notes; the rest are omitted
max_note_tokens = 300              # largest note accepted by `note add`
auto_anchor_k = 3                  # documents auto-anchored to a note
auto_anchor_ratio = 0.5            # min score of an auto-anchor vs the best hit
max_symbols = 10                   # symbol anchors taken from the note text

[server]
transport = "stdio"                # MCP transport: stdio or http
http_host = "127.0.0.1"
http_port = 8765
http_token = "change-me"             # bearer token; required off loopback

[log]
level = "INFO"                     # DEBUG, INFO, WARNING, ERROR
```

## Chunk settings only affect new indexing

Changing `chunk.*` does not rebuild the existing index. To apply new chunk
settings to a library, run a full rebuild:

```bash
virtudoc reindex mylib
```

## Auto-refresh on tool calls

With `index.auto_refresh = true` (default), every `get-library-docs` call
first checks the source against the walk snapshot recorded at the start of
the last indexing pass: a difference in file count, newest mtime or total
size triggers a cheap incremental reindex before the search. An edit made
during a pass is caught because the snapshot predates it, and a size change
with an unchanged mtime is caught as well; a same-size edit that keeps the
mtime is the documented limit. Set it to `false` on huge documentation
trees or when another indexing process shares the data directory.

## Environment variables

- `VIRTUDOC_HOME` — data directory override (default `~/.virtudoc`).
  Handy for experiments; remember that agents spawn `serve` with a default
  environment, so they use the default directory unless you set `env` in
  the MCP server config.
- `VIRTUDOC_HTTP_TOKEN` — bearer token override for streamable HTTP. It takes
  precedence over `server.http_token` and is required for non-loopback hosts.
