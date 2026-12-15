# VirtuDoc Documentation

VirtuDoc is a local documentation server for AI agents. It indexes
documentation from local directories and git repositories into a SQLite
database with FTS5 full-text search, and serves relevant fragments to an
agent through MCP tools. Indexing and querying local files work without a
network connection. The `fetch` command downloads remote documentation.

An MCP client receives matching snippets and notes. If it uses a hosted
model, that context may leave your machine. For a disconnected deployment,
use a local client and model, [install the offline kit](installation.md#install-on-a-disconnected-machine)
and [preview the documentation bundle](cli.md#preview-an-offline-bundle)
before transferring it.

## What it gives an agent

- Answers from **your** documentation: internal SDKs, proprietary
  integrations, team conventions — things no cloud service can know.
- Fresh results: the requested library is refreshed incrementally when the
  server first needs it.
- Context economy: the agent pulls exactly the fragments it needs under a
  token budget instead of receiving whole files.
- Team knowledge: project notes are delivered together with documentation.
- Version awareness: a warning appears when the indexed docs drift from the
  version pinned in your project's dependency manifest.

## How it works at a glance

1. You register documentation sources with one CLI command
   (`virtudoc add`). Files are parsed, split into chunks along headings and
   stored in a local SQLite database.
2. You register the MCP server in your agent's config once.
3. The agent calls `find-library` to find a library, then
   `get-library-docs` to fetch fragments, notes and section trees.

## Where to go next

- [Installation](installation.md)
- [Getting started](getting-started.md)
- [CLI reference](cli.md)
- [MCP integration and tools](mcp.md) (including the bundled
  `skills/virtudoc-docs` agent skill)
- [Configuration](configuration.md)
- [Indexing and chunking](indexing.md)
- [How search works](search.md)
- [Project notes](notes.md)
- [Version drift warnings](versions.md)
- [Troubleshooting](troubleshooting.md)
