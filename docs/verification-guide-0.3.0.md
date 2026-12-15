# Verification guide for 0.3.0

Run the examples in a scratch directory with synthetic data. Use a build
from `main` for the offline transfer checks. The original `v0.3.0` tag
predates the source export fixes. See the [release notes](release-notes-0.3.0.md).

```sh
mkdir -p /tmp/vd-verify && cd /tmp/vd-verify
VIRTUDOC=virtudoc   # installed 0.3.0
virtudoc --help | head -1   # sanity
```

Each project below uses a private `DATA_DIR` to avoid touching the real
`~/.virtudoc` index.

## 1. Grounding, Python (the headline)

```sh
cd /tmp/vd-verify
mkdir -p pyproj/.venv/lib/python3.14/site-packages/mylib-1.0.dist-info
mkdir -p pyproj/.venv/lib/python3.14/site-packages/mylib
mkdir -p pyproj/docs
printf 'home = /usr\nversion = 3.14.0\n' > pyproj/.venv/pyvenv.cfg

# fake installed package: has connect, no start_blocking
printf 'Metadata-Version: 2.1\nName: mylib\nVersion: 1.0.0\n' > \
  pyproj/.venv/lib/python3.14/site-packages/mylib-1.0.dist-info/METADATA
printf 'mylib\n' > pyproj/.venv/lib/python3.14/site-packages/mylib-1.0.dist-info/top_level.txt
printf 'def connect():\n    """Open a connection."""\n' > \
  pyproj/.venv/lib/python3.14/site-packages/mylib/__init__.py

# docs that claim a symbol the installed release does not have
cat > pyproj/docs/guide.md <<'EOF'
# mylib

## Client

Call `connect()` to open a connection, then use `start_blocking()` to wait.
EOF

VIRTUDOC_HOME=/tmp/vd-verify/data $VIRTUDOC add /tmp/vd-verify/pyproj/docs --name mylib
VIRTUDOC_HOME=/tmp/vd-verify/data $VIRTUDOC search "connect start_blocking" --name mylib
```

Then check grounding through MCP (see section 10) with `projectPath` =
`/tmp/vd-verify/pyproj` and query `connect() start_blocking()`. Expect:

- `grounding.status`: `code_contradicts`
- `grounding.absent`: `["start_blocking"]`
- `grounding.confirmed` contains `connect`, `source_locations` has a `file:line`

Change the query to just `connect()` → `grounding.status`: `verified`.
A query without callable syntax (plain `connect`) yields `skipped` — the identifier extractor needs `()` or a dotted form. Point `projectPath` at a directory without a venv → `not_installed`.

## 2. Grounding, Go (module cache and vendor)

```sh
mkdir -p /tmp/vd-verify/go-cache/example.com/team/lib@v1.2.0
mkdir -p /tmp/vd-verify/goproj
printf 'module example.com/app\n\ngo 1.25\n\nrequire example.com/team/lib v1.2.0\n' \
  > /tmp/vd-verify/goproj/go.mod
printf 'package lib\n\nfunc Connect() error { return nil }\n' > \
  /tmp/vd-verify/go-cache/example.com/team/lib@v1.2.0/lib.go

GOMODCACHE=/tmp/vd-verify/go-cache VIRTUDOC_HOME=/tmp/vd-verify/data2 \
  $VIRTUDOC add /tmp/vd-verify/goproj --name lib-go
```

Via MCP with `projectPath=/tmp/vd-verify/goproj` and `GOMODCACHE` set in the
server environment, query `Connect`. Expect `grounding.status: verified`,
`origin: module_cache`. Delete the cache dir and re-ask → `not_installed`
(vendor fallback only applies when `vendor/` exists; test it by creating
`goproj/vendor/example.com/team/lib/lib.go` plus `vendor/modules.txt` containing
`# example.com/team/lib v1.2.0` → `origin: vendor`).

## 3. go.work workspaces

```sh
mkdir -p /tmp/vd-verify/wsa /tmp/vd-verify/wsb
printf 'module example.com/a\n\ngo 1.25\n\nrequire github.com/aa/bb v0.1.0\n' \
  > /tmp/vd-verify/wsa/go.mod
cat > /tmp/vd-verify/go.work <<'EOF'
go 1.25

use (
	./wsa
	./wsb
)

replace github.com/aa/bb => ./wsa
EOF

VIRTUDOC_HOME=/tmp/vd-verify/data3 $VIRTUDOC init /tmp/vd-verify
```

Expect `github.com/aa/bb` reported as `unknown (go.work)` — the workspace
replace to a local directory wins over the member `require`, and a local
replace carries no resolvable version (that is the Go syntax). A replace to
a module version (`replace a => b v2.0.0`) resolves the target module at
that version.

## 4. Freshness / drift

```sh
mkdir -p /tmp/vd-verify/driftproj/docs && cd /tmp/vd-verify/driftproj
git init -q . && git config user.email t@t && git config user.name t
printf '# Guide\n\nUse the setup command.\n' > docs/guide.md
git add . && git commit -qm initial
cd /tmp/vd-verify
VIRTUDOC_HOME=/tmp/vd-verify/data4 $VIRTUDOC add /tmp/vd-verify/driftproj/docs --name drift-lib
```

Via MCP, ask something about `setup` and note `source_changed_since_index:
false`. Then edit the file and commit again:

```sh
cd /tmp/vd-verify/driftproj
printf '\n## Extra\n\nNew content.\n' >> docs/guide.md && git commit -qam extra
```

Re-ask (or run `virtudoc doctor`):

- `source_changed_since_index: true` (after the 30 s TTL passes; or restart
  the server)
- doctor: `drift` section shows `moved` for the library
- `virtudoc update` reindexes; the new content becomes searchable and
  `index_age_seconds` drops to ~0

## 5. Provenance

With `drift-lib` indexed (section 4), ask via MCP for the setup fragment.
Expect on the snippet:

- `source`: `guide.md` (relative path)
- `lines`: `[1, 3]`-ish span matching the paragraph (exact numbers depend on
  the file; line numbers must match where the text actually is)
- `commit`: the HEAD sha of `driftproj` (`git rev-parse HEAD` to compare)
- `lines: null` + `commit: null` for a non-git source (register one with
  `add` on a plain directory and compare)

## 6. Multiple sources

```sh
mkdir -p /tmp/vd-verify/repo-src /tmp/vd-verify/site-src
printf '# Widget\n\nUse widget_connect() to open a session.\n' > /tmp/vd-verify/repo-src/README.md
printf '# Widget\n\nUse widget_connect() to open a session.\n' > /tmp/vd-verify/site-src/index.md
VIRTUDOC_HOME=/tmp/vd-verify/data6 $VIRTUDOC add /tmp/vd-verify/repo-src --name widget
VIRTUDOC_HOME=/tmp/vd-verify/data6 $VIRTUDOC link-source widget /tmp/vd-verify/site-src --kind site
VIRTUDOC_HOME=/tmp/vd-verify/data6 $VIRTUDOC list
VIRTUDOC_HOME=/tmp/vd-verify/data6 $VIRTUDOC search "widget_connect" --name widget
```

Expect: `list` shows `Secondary: 1`; search returns the fragment **once**
(the repo copy, rank 1 — check `source_rank: 1`; the site copy is suppressed
as a cross-source duplicate, because the two texts are identical). Remove the repo source content test by unlinking
and re-asking if you want to see the site copy surface:

```sh
VIRTUDOC_HOME=/tmp/vd-verify/data6 $VIRTUDOC unlink-source widget /tmp/vd-verify/site-src
```

## 7. Offline guarantee

```sh
# From the repository root with development dependencies installed
python -m pytest tests/test_offline.py tests/test_bundle.py -q
```

Expect all tests to pass. For the manual variant, run a CLI command with the
network unreachable (`unshare -rn virtudoc doctor` on Linux) — everything
except `fetch` works, `fetch` fails.

## 8. Air-gap transfer

```sh
VIRTUDOC_HOME=/tmp/vd-verify/data8 $VIRTUDOC add /tmp/vd-verify/repo-src --name bundle-lib
VIRTUDOC_HOME=/tmp/vd-verify/data8 $VIRTUDOC export --with-index /tmp/vd-verify/bundle.tar.gz
# simulate another machine
VIRTUDOC_HOME=/tmp/vd-verify/data8b $VIRTUDOC import --from-bundle /tmp/vd-verify/bundle.tar.gz
VIRTUDOC_HOME=/tmp/vd-verify/data8b $VIRTUDOC search "widget_connect" --name bundle-lib
VIRTUDOC_HOME=/tmp/vd-verify/data8b $VIRTUDOC doctor
```

Expect: import prints the installed bundle, search still serves the
fragments from the moved index. The source directory exists on this machine,
so doctor reports no problem for it; hide it and re-run doctor to see the
missing-source warning:

```sh
mv /tmp/vd-verify/repo-src /tmp/vd-verify/repo-src.hidden
VIRTUDOC_HOME=/tmp/vd-verify/data8b $VIRTUDOC doctor   # WARN ... source directory missing
mv /tmp/vd-verify/repo-src.hidden /tmp/vd-verify/repo-src
```

For a rebuildable copy, preview the files and then repeat the export
without `--dry-run`.

```sh
VIRTUDOC_HOME=/tmp/vd-verify/data8 $VIRTUDOC export --with-index /tmp/vd-verify/full.tar.gz --include-sources --dry-run
VIRTUDOC_HOME=/tmp/vd-verify/data8 $VIRTUDOC export --with-index /tmp/vd-verify/full.tar.gz --include-sources
VIRTUDOC_HOME=/tmp/vd-verify/data8c $VIRTUDOC import --from-bundle /tmp/vd-verify/full.tar.gz
VIRTUDOC_HOME=/tmp/vd-verify/data8c $VIRTUDOC reindex bundle-lib
```

Check for zero indexing errors and repeat the search on the receiving machine.

Corruption check: flip one byte in the bundle and import → clear checksum
error, destination data dir untouched.

## 9. Leak scanning

```sh
mkdir -p /tmp/vd-verify/leaks-docs
printf '# Internals\n\nDeploy with AKIAIOSFODNN7EXAMPLE.\nValue is a placeholder.\n' \
  > /tmp/vd-verify/leaks-docs/secrets.md
VIRTUDOC_HOME=/tmp/vd-verify/data9 $VIRTUDOC add /tmp/vd-verify/leaks-docs --name leaks-lib
VIRTUDOC_HOME=/tmp/vd-verify/data9 $VIRTUDOC doctor --leaks
```

Expect: one finding for the AWS key id, masked (`AKIAIOSFODNN7...`), no
finding for the placeholder line, and no full secret anywhere in the output.
With `--strict` doctor exits non-zero.

## 10. MCP end-to-end

```sh
VIRTUDOC_HOME=/tmp/vd-verify/data9 $VIRTUDOC mcp-config   # prints the client snippet
VIRTUDOC_HOME=/tmp/vd-verify/data9 $VIRTUDOC serve        # stdio; or: serve --http 8737
```

Point your MCP client (Claude Code, Cursor, etc.) at the printed config, then:

1. `find-library` for a registered name → `local/<name>`.
2. `get-library-docs` with a query and `projectPath` of a project with a
   manifest/venv → check `grounding`, `coverage`, `version_mismatch`,
   `source_changed_since_index`, `index_age_seconds`, snippet `lines`/`commit`.
3. Ask the agent to use a symbol listed in `grounding.absent` — it must refuse
   and report it (the eval `evals/grounding_contract/run.py` pins this
   behavior offline; run it with
   `.venv/bin/python evals/grounding_contract/run.py` from the repo).
