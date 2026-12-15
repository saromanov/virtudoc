"""Exercise installed wheels in two separate offline containers."""

import asyncio
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def cli(*args):
    return subprocess.check_output(["virtudoc", *args], text=True)


async def query(project):
    params = StdioServerParameters(command="virtudoc", args=["serve"], env=dict(os.environ))
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()

        async def call(tool, **args):
            result = await client.call_tool(tool, {**args, "projectPath": str(project)})
            return json.loads(result.content[0].text)

        found = await call("find-library", libraryName="demo", query="OfflineTopic")
        assert found["resolved_version"] == "1.0"
        library = found["libraries"][0]
        assert library["version_status"] == "match"
        docs = await call("get-library-docs", libraryId=library["id"], query="OfflineTopic")
        assert docs["documentation_version"] == "1.0"
        return sorted((s["source_rank"], s["text"]) for s in docs["snippets"])


def main(role):
    project = Path.cwd() / "consumer"
    project.mkdir()
    (project / "requirements.txt").write_text("demo==1.0\n")
    bundle = Path("/transfer/docs.tar.gz")
    expected = [(1, "OfflineTopic overview"), (3, "OfflineTopic reference")]
    if role == "sender":
        for name, (_, text) in zip(("guide", "api"), expected, strict=True):
            root = Path(name)
            root.mkdir()
            (root / "page.md").write_text(text)
            (root / ".env").write_text("fixture")
            (root / ".virtudocignore").write_text("private.md")
            (root / "private.md").write_text("excluded")
        cli("add", "guide", "--name", "demo", "--version", "1.0")
        cli("link-source", "demo", "api", "--rank", "3", "--kind", "site")
        assert asyncio.run(query(project)) == expected
        cli("export", "--with-index", bundle, "--include-sources")
        with tarfile.open(bundle) as archive:
            assert sorted(Path(m).name for m in archive.getnames()) == [
                "bundle.json",
                "index.db",
                "page.md",
                "page.md",
            ]
    else:
        assert not Path("guide").exists() and not Path("api").exists()
        cli("import", "--from-bundle", bundle)
        assert asyncio.run(query(project)) == expected
        assert "errors: 0" in cli("reindex", "demo")
        assert "OfflineTopic reference" in cli("search", "OfflineTopic")
        assert asyncio.run(query(project)) == expected
        cli("doctor")
    print(f"Offline {role} checks passed")


if __name__ == "__main__":
    main(sys.argv[1])
