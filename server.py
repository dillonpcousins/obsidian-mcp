#!/usr/bin/env python3
"""An MCP server that gives an AI agent read/write access to a Markdown vault.

Points at any folder of Markdown files -- Obsidian, Logseq, or a plain notes
directory -- and exposes four tools:

    search_notes   full-text search with surrounding context
    read_note      read one note by relative path
    list_notes     enumerate notes, optionally under a subfolder
    write_note     create or append to a note

Configure with environment variables:

    VAULT_ROOT      path to the vault           (default: current directory)
    VAULT_READONLY  set to 1 to disable writes  (default: writes enabled)

Run:
    VAULT_ROOT=/path/to/vault python server.py

Register with Claude Code by adding to .mcp.json:

    {"mcpServers": {"vault": {
        "command": "python",
        "args": ["/path/to/server.py"],
        "env": {"VAULT_ROOT": "/path/to/vault"}}}}
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import List

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

VAULT_ROOT = Path(os.environ.get("VAULT_ROOT", ".")).resolve()
READONLY = os.environ.get("VAULT_READONLY", "").strip() in ("1", "true", "yes")
MAX_RESULTS = int(os.environ.get("VAULT_MAX_RESULTS", "20"))
MAX_BYTES = int(os.environ.get("VAULT_MAX_BYTES", "100000"))
SKIP_DIRS = {".git", ".obsidian", "node_modules", "__pycache__", ".trash"}

app = Server("obsidian-mcp")


def _safe_path(rel: str) -> Path:
    """Resolve a caller-supplied path, refusing anything outside the vault.

    Without this, `../../.ssh/id_rsa` is a valid note path. The check is
    resolve-then-compare, not a string prefix test, because symlinks and `..`
    both defeat string comparison.
    """
    p = (VAULT_ROOT / rel).resolve()
    if not p.is_relative_to(VAULT_ROOT):
        raise ValueError(f"path escapes the vault: {rel}")
    return p


def _iter_notes():
    for path in VAULT_ROOT.rglob("*.md"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        yield path


@app.list_tools()
async def list_tools() -> List[Tool]:
    tools = [
        Tool(
            name="search_notes",
            description="Full-text search across the vault. Returns matching "
                        "notes with surrounding context lines.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "text or regular expression"},
                    "regex": {"type": "boolean", "default": False},
                    "limit": {"type": "integer", "default": MAX_RESULTS},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="read_note",
            description="Read a single note by its path relative to the vault root.",
            inputSchema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        ),
        Tool(
            name="list_notes",
            description="List notes in the vault, optionally limited to a subfolder.",
            inputSchema={
                "type": "object",
                "properties": {
                    "folder": {"type": "string", "default": ""},
                    "limit": {"type": "integer", "default": 200},
                },
            },
        ),
    ]
    if not READONLY:
        tools.append(Tool(
            name="write_note",
            description="Create a note, or append to one that already exists.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "append": {"type": "boolean", "default": False},
                },
                "required": ["path", "content"],
            },
        ))
    return tools


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> List[TextContent]:
    try:
        if name == "search_notes":
            return [TextContent(type="text", text=_search(**arguments))]
        if name == "read_note":
            return [TextContent(type="text", text=_read(arguments["path"]))]
        if name == "list_notes":
            return [TextContent(type="text", text=_list(**arguments))]
        if name == "write_note":
            if READONLY:
                return [TextContent(type="text",
                                    text="Vault is read-only (VAULT_READONLY set).")]
            return [TextContent(type="text", text=_write(**arguments))]
        return [TextContent(type="text", text=f"Unknown tool: {name}")]
    except Exception as e:
        # Return the error to the agent rather than dying -- a crashed server
        # is a silent tool, and a silent tool is worse than a failing one.
        return [TextContent(type="text", text=f"{type(e).__name__}: {e}")]


def _search(query: str, regex: bool = False, limit: int = MAX_RESULTS) -> str:
    pattern = re.compile(query if regex else re.escape(query), re.IGNORECASE)
    out, found = [], 0
    for path in _iter_notes():
        if found >= limit:
            break
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines):
            if pattern.search(line):
                rel = path.relative_to(VAULT_ROOT).as_posix()
                lo, hi = max(0, i - 1), min(len(lines), i + 2)
                ctx = "\n".join(f"    {lines[j]}" for j in range(lo, hi))
                out.append(f"{rel}:{i + 1}\n{ctx}")
                found += 1
                break                       # one hit per note keeps it readable
    if not out:
        return f"No matches for {query!r}."
    return f"{found} note(s) matched {query!r}:\n\n" + "\n\n".join(out)


def _read(path: str) -> str:
    p = _safe_path(path)
    if not p.exists():
        return f"Not found: {path}"
    text = p.read_text(encoding="utf-8", errors="ignore")
    if len(text) > MAX_BYTES:
        return text[:MAX_BYTES] + f"\n\n[truncated at {MAX_BYTES} bytes]"
    return text


def _list(folder: str = "", limit: int = 200) -> str:
    base = _safe_path(folder) if folder else VAULT_ROOT
    if not base.exists():
        return f"No such folder: {folder}"
    rels = sorted(p.relative_to(VAULT_ROOT).as_posix()
                  for p in _iter_notes()
                  if p.is_relative_to(base))
    shown = rels[:limit]
    more = f"\n... and {len(rels) - limit} more" if len(rels) > limit else ""
    return f"{len(rels)} note(s):\n" + "\n".join(shown) + more


def _write(path: str, content: str, append: bool = False) -> str:
    p = _safe_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if append and p.exists():
        with p.open("a", encoding="utf-8") as f:
            f.write("\n" + content)
        return f"Appended {len(content)} chars to {path}"
    p.write_text(content, encoding="utf-8")
    return f"Wrote {len(content)} chars to {path}"


async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
