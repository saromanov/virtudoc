# VirtuDoc 0.4.0

- Install VirtuDoc without network access using a checksummed wheel bundle. Transfer an index and its linked documentation sources between offline machines.
- Set up the MCP server in Codex and OpenCode. Generate project guidance with `virtudoc init --questions` and optionally export validated pinned notes to the agent file.
- Distinguish documented definitions, examples and mentions in MCP results. Each snippet carries its library and documentation version. Search returns results in a consistent order when scores tie.
- Check simple Python calls against installed source without executing dependency code. Run `virtudoc doctor --notes --strict` to flag missing or unverified API references in team notes.
- Resolve Go dependencies indexed under their full module paths. Check the installed VirtuDoc version with `virtudoc --version`.

Static argument checking covers simple Python calls where the installed declaration is available. Offline installer bundles target a specific platform and Python minor version.
