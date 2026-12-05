# projgraph

A Claude Code skill that builds a cached graph of a repository and uses it to decide what an agent should read.

- `build`: scans files (Python AST, JS/TS imports, Markdown links), caches by hash, ranks with PageRank.
- `query "<task>" --budget N`: returns the files most likely needed, with symbols and line numbers, fitted to a token budget.
- `neighbors`, `stats`: dependency lookup, hubs, cycles, unconnected files.
- `html`: a single-file interactive viewer with a force graph and a directory-level architecture diagram.

Standard library only (tested on Python 3.9 and later; the version is not enforced at runtime). Output goes to `<repo>/.projgraph/`, excluded via `.git/info/exclude`; tracked files are never changed.

Install: `ln -s "$PWD" ~/.claude/skills/projgraph`. Run tests: `python3 -m unittest discover -s tests`.

Limits: static imports only, keyword plus graph ranking (no embeddings), files over 400 KB skipped.

License: MIT, see [LICENSE](LICENSE).
