---
name: projgraph
description: Build and query a cached project graph (files, symbols, imports, tests) to manage what goes into an agent's context, and open it as an interactive local HTML viewer with a directory-level architecture diagram. Use when the user asks for a project graph, a context map, "which files do I need for this task", an architecture or flow diagram of a repo, or invokes /projgraph. Also use at the start of a large task to pick files within a token budget instead of reading the whole repo. Read-only for the repo; output goes to .projgraph/, which is excluded through .git/info/exclude.
---

# projgraph: project graph, context picker and viewer

The graph is built from the code itself (Python `ast`, JS/TS import regexes, Markdown links), cached per file by hash, and ranked with PageRank over imports. Nothing is sent anywhere.

## Commands

`P=${CLAUDE_SKILL_DIR:-$HOME/.claude/skills/projgraph}/scripts/projgraph.py`

| Goal | Command |
|---|---|
| Build or refresh (incremental, ~0.1 s when unchanged) | `python3 $P build <repo>` |
| Files for a task, within a token budget | `python3 $P query "<task in words>" --path <repo> --budget 6000` |
| What a file imports, who imports it, its tests | `python3 $P neighbors <file> --path <repo>` |
| Hubs, cycles, unconnected files | `python3 $P stats <repo>` |
| Interactive viewer (graph + architecture diagram) | `python3 $P html <repo> --open` |

## How to use it for context management

1. Run `query` with the task in plain words before reading files. Read the listed files first, in order. The output already shows symbols with line numbers, so for a file listed under "bütçeye sığmadı" read only the symbol ranges.
2. Widen only when needed: `--hops 2`, a larger `--budget`, or `neighbors <file>`.
3. Queries work best in the language of the identifiers. For another language add project terms to `<repo>/.projgraph/aliases.json`, for example `{"konsül": ["consensus", "council"]}`. A small Turkish to English developer dictionary is built in.
4. After large edits run `build` again; unchanged files are reused from the cache.

## Limits to state honestly

- Static analysis only. Imports with a literal name are followed, including Python `importlib.import_module("pkg.mod")` and `__import__("pkg")`, and JS/TS `import()`; names computed at run time, plugin registries and string-based wiring are not seen.
- JS/TS aliases come from `tsconfig.json` / `jsconfig.json` (`paths`, `baseUrl`), with `@/` as a fallback. Other bundler aliases (for example only in `vite.config`) are not read.
- Ranking is keyword and graph based, not semantic. When no query word appears in the code, `query` says which words matched nothing and shows the alias line to add. A built-in Turkish to English developer dictionary covers common words; project terms go in `.projgraph/aliases.json`.
- Files over 1 MB and non-code files (images, lock files, JSON) are skipped; the skipped large files are listed by `stats`.

## Viewer

`html` writes `.projgraph/graph.html`, one file, no network. Tab "Graf": force layout, search, directory filter, click for symbols and neighbours, and a task box that highlights the files `query` would pick. Tab "Mimari şema": directories as boxes in layers, importers on the left and shared code on the right; drag to pan, wheel or pinch to zoom, double-click or "Sığdır" to fit, hover a box to light its dependencies.
