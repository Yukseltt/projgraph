#!/usr/bin/env python3
"""projgraph: a cached project graph for managing what goes into an agent's context.

Commands
  build   [path]                     scan the repo, update the cache, write graph.json
  query   "<text>" [--budget N]      rank files for a task and fit them into a token budget
  neighbors <file>                   what a file imports and who imports it
  stats                              size, hubs, cycles
  html    [path] [--open]            write a self-contained interactive viewer

Standard library only. Output lives in <repo>/.projgraph and is excluded through
.git/info/exclude, so no tracked file changes.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import webbrowser
from collections import Counter, defaultdict
from pathlib import Path

VERSION = 3
SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "env", "__pycache__", "dist", "build", ".next", ".projgraph",
    ".orchestra", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "coverage", ".idea", ".vscode",
    "site-packages", ".turbo", ".cache", "target",
}
LANG = {
    ".py": "python", ".js": "js", ".jsx": "js", ".ts": "js", ".tsx": "js", ".mjs": "js", ".cjs": "js",
    ".md": "md", ".sql": "other", ".toml": "other", ".yml": "other", ".yaml": "other", ".html": "other",
    ".css": "other", ".sh": "other",
}
JS_EXT = [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"]
MAX_BYTES = 1_000_000
MAX_TERMS = 80
STOP = set(
    "the and for with from that this not are was but you all can has have self cls none true false return "
    "import def class var let const new function else elif while try except raise pass del lambda "
    "bir ve ile için olan gibi daha çok ama veya bu şu".split()
)


# --------------------------------------------------------------------------- scanning

def git_files(root: Path):
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-co", "--exclude-standard", "-z"],
            capture_output=True, check=True,
        ).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        return None
    return [p for p in out.split("\0") if p]


def list_files(root: Path):
    files = git_files(root)
    if files is None:
        files = []
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if d not in SKIP_DIRS]
            for f in fn:
                files.append(os.path.relpath(os.path.join(dp, f), root))
    keep, big = [], []
    for rel in files:
        parts = Path(rel).parts
        if any(p in SKIP_DIRS for p in parts):
            continue
        if Path(rel).suffix.lower() not in LANG:
            continue
        full = root / rel
        try:
            if not full.is_file():
                continue
            if full.stat().st_size > MAX_BYTES:
                big.append({"file": rel.replace(os.sep, "/"), "bytes": full.stat().st_size})
                continue
        except OSError:
            continue
        keep.append(rel.replace(os.sep, "/"))
    return sorted(set(keep)), big


FOLD = str.maketrans({"ç": "c", "ğ": "g", "ı": "i", "ö": "o", "ş": "s", "ü": "u", "â": "a", "î": "i", "û": "u", "\u0307": None})
# small generic Turkish -> English developer vocabulary; project terms go in .projgraph/aliases.json
TR_EN = {
    "hata": ["error", "exception", "fail"], "süre": ["timeout", "duration", "time"], "zaman": ["time", "timeout"],
    "aşımı": ["timeout"], "arama": ["search", "query"], "ara": ["search"], "veritabanı": ["database", "db", "store"],
    "kullanıcı": ["user"], "giriş": ["login", "auth"], "oturum": ["session"], "sunucu": ["server"],
    "önbellek": ["cache"], "ayar": ["config", "settings"], "yapılandırma": ["config", "settings"],
    "bağımlılık": ["dependency", "import"], "güvenlik": ["security", "auth"], "kimlik": ["auth", "identity"],
    "dosya": ["file"], "yükle": ["upload"], "indir": ["download"], "sıra": ["queue", "order"], "bütçe": ["budget"],
    "sınır": ["limit"], "puan": ["score"], "puanlama": ["score", "scoring"], "sonuç": ["result"],
    "istek": ["request"], "yanıt": ["response"], "uç": ["endpoint", "route"], "akış": ["flow", "workflow", "pipeline"],
    "çıkarım": ["extract", "inference"], "model": ["model", "llm"], "belge": ["document", "doc"],
}


def fold(text: str) -> str:
    return text.lower().translate(FOLD)


def split_ident(word: str):
    word = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", word)
    return [fold(w) for w in re.split(r"[^\w]+|_", word) if w]


def top_terms(text: str):
    cnt = Counter()
    for w in re.findall(r"[^\W\d]\w{2,}", text, flags=re.UNICODE):
        for part in split_ident(w):
            if len(part) >= 3 and part not in STOP and not part.isdigit():
                cnt[part] += 1
    return [t for t, _ in cnt.most_common(MAX_TERMS)]


# --------------------------------------------------------------------------- parsers

def parse_python(text: str):
    info = {"summary": "", "symbols": [], "raw_imports": []}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return info
    doc = ast.get_docstring(tree)
    if doc:
        info["summary"] = doc.strip().splitlines()[0][:160]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                info["raw_imports"].append({"level": 0, "module": a.name, "names": []})
        elif isinstance(node, ast.ImportFrom):
            info["raw_imports"].append(
                {"level": node.level or 0, "module": node.module or "", "names": [a.name for a in node.names]}
            )
    for node in ast.walk(tree):  # importlib.import_module("pkg.mod") and __import__("pkg") with a literal name
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            lit = node.args[0].value
            if name in ("import_module", "__import__") and lit and not lit.startswith("."):
                info["raw_imports"].append({"level": 0, "module": lit, "names": [], "dynamic": True})
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            d = (ast.get_docstring(node) or "").strip().splitlines()
            info["symbols"].append({"name": node.name, "kind": kind, "line": node.lineno, "doc": d[0][:120] if d else ""})
            if isinstance(node, ast.ClassDef):
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and not sub.name.startswith("__"):
                        info["symbols"].append(
                            {"name": f"{node.name}.{sub.name}", "kind": "method", "line": sub.lineno, "doc": ""}
                        )
    return info


JS_IMPORT = re.compile(
    r"""(?:import\s+(?:[\w*{}\s,]+?\s+from\s+)?|export\s+(?:[\w*{}\s,]+?\s+)from\s+|require\(\s*|import\(\s*)['"]([^'"]+)['"]"""
)
JS_SYMBOL = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(function|class|const|let|type|interface|enum)\s+([A-Za-z_$][\w$]*)", re.M
)
JS_FUNC = re.compile(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.M)
JS_ARROW = re.compile(r"^const\s+([A-Z][\w$]*)\s*=\s*(?:\([^)]*\)|[\w$]+)\s*(?::[^=]+)?=>", re.M)


def parse_js(text: str):
    info = {"summary": "", "symbols": [], "raw_imports": []}
    for m in JS_IMPORT.finditer(text):
        info["raw_imports"].append({"spec": m.group(1)})
    seen = set()
    for rx, kind_group in ((JS_SYMBOL, True), (JS_FUNC, False), (JS_ARROW, False)):
        for m in rx.finditer(text):
            name = m.group(2) if kind_group else m.group(1)
            if name in seen:
                continue
            seen.add(name)
            kind = m.group(1) if kind_group else ("component" if rx is JS_ARROW else "function")
            info["symbols"].append({"name": name, "kind": kind, "line": text.count("\n", 0, m.start()) + 1, "doc": ""})
    for line in text.splitlines()[:12]:
        s = line.strip()
        if s.startswith(("//", "/*", "*")) and len(s) > 6:
            info["summary"] = s.lstrip("/* ").strip()[:160]
            break
    info["symbols"] = info["symbols"][:60]
    return info


MD_LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")


def parse_md(text: str):
    info = {"summary": "", "symbols": [], "raw_imports": []}
    for i, line in enumerate(text.splitlines(), 1):
        m = re.match(r"^(#{1,3})\s+(.+)$", line)
        if m:
            if not info["summary"]:
                info["summary"] = m.group(2).strip()[:160]
            if len(info["symbols"]) < 40:
                info["symbols"].append({"name": m.group(2).strip()[:80], "kind": "heading", "line": i, "doc": ""})
    for m in MD_LINK.finditer(text):
        if not re.match(r"^[a-z]+:", m.group(1)):
            info["raw_imports"].append({"spec": m.group(1)})
    return info


PARSERS = {"python": parse_python, "js": parse_js, "md": parse_md}


# --------------------------------------------------------------------------- resolving

def resolve_python(imp, src: str, files: set):
    out = set()
    src_dir = Path(src).parent
    level = imp["level"]
    mod = [p for p in imp["module"].split(".") if p]
    bases = []
    if level:
        base = src_dir
        for _ in range(level - 1):
            base = base.parent
        bases = [base]
    else:
        bases = [Path(".")] + [src_dir] + list(src_dir.parents)
    for base in bases:
        found_sub, found_mod = set(), set()
        # `from pkg import sub` depends on pkg/sub.py, not on pkg/__init__.py, when sub is a module
        for names, bucket in [([n], found_sub) for n in imp["names"]] + [([], found_mod)]:
            parts = mod + names
            if not parts:
                continue
            p = os.path.normpath((base / Path(*parts)).as_posix()).replace(os.sep, "/")
            for cand in (p + ".py", p + "/__init__.py"):
                if cand in files and cand != src:
                    bucket.add(cand)
        out |= found_sub or found_mod
        if out and not level:
            break
    return out


def load_ts_aliases(root: Path):
    """[(prefix, [base dirs relative to the repo root])] from tsconfig/jsconfig `paths` and `baseUrl`."""
    out, seen = [], set()
    cfgs = []
    for name in ("tsconfig.json", "jsconfig.json", "tsconfig.app.json", "tsconfig.base.json"):
        cfgs += [root / name] + [root / d / name for d in ("frontend", "web", "client", "app", "src", "packages")]
    for cfg in cfgs:
        if cfg in seen or not cfg.is_file():
            continue
        seen.add(cfg)
        try:
            raw = cfg.read_text(encoding="utf-8")
            raw = re.sub(r"/\*.*?\*/|(?<![:\"'])//[^\n]*", "", raw, flags=re.S)
            co = json.loads(re.sub(r",\s*([}\]])", r"\1", raw)).get("compilerOptions", {})
        except (OSError, ValueError):
            continue
        cdir = cfg.parent.relative_to(root)
        base = cdir / co.get("baseUrl", ".")
        for pat, targets in (co.get("paths") or {}).items():
            if not pat.endswith("*"):
                continue
            bases = [os.path.normpath((base / t[:-1]).as_posix()).replace(os.sep, "/") for t in targets if t.endswith("*")]
            if bases:
                out.append((pat[:-1], bases))
        if co.get("baseUrl") and co["baseUrl"] not in (".", "./"):
            out.append(("", [os.path.normpath(base.as_posix()).replace(os.sep, "/")]))
    return out


def resolve_spec(spec: str, src: str, files: set, plain_relative=False, ts_alias=()):
    out = set()
    src_dir = Path(src).parent
    aliased = [Path(b) / spec[len(pre):] for pre, bs in ts_alias if pre and spec.startswith(pre) for b in bs]
    if aliased:
        bases = aliased
    elif spec.startswith("@/"):
        bases = [Path("src") / spec[2:]]
    elif spec.startswith("."):
        bases = [src_dir / spec]
    elif plain_relative:  # Markdown: [x](docs/a.md) is relative to the file, then to the repo root
        bases = [src_dir / spec, Path(spec)]
    else:
        bases = [Path(b) / spec for pre, bs in ts_alias if pre == "" for b in bs]  # tsconfig baseUrl imports
        if not bases:
            return out
    for b in bases:
        p = os.path.normpath(b.as_posix()).replace(os.sep, "/")
        cands = [p] + [p + e for e in JS_EXT + [".md"]] + [p + "/index" + e for e in JS_EXT]
        for c in cands:
            if c in files and c != src:
                out.add(c)
                break
    return out


def external_name(imp):
    if "spec" in imp:
        s = imp["spec"]
        if s.startswith((".", "@/")) or re.match(r"^[a-z]+:", s):
            return None
        parts = s.split("/")
        return "/".join(parts[:2]) if s.startswith("@") else parts[0]
    if imp["level"]:
        return None
    return (imp["module"].split(".")[0]) or None


# --------------------------------------------------------------------------- build

def exclude_output(root: Path, outdir: Path):
    gi = root / ".git"
    if gi.is_dir():
        ex = gi / "info" / "exclude"
        try:
            ex.parent.mkdir(parents=True, exist_ok=True)
            cur = ex.read_text(encoding="utf-8") if ex.exists() else ""
            if ".projgraph/" not in cur.splitlines():
                ex.write_text(cur + ("" if cur.endswith("\n") or not cur else "\n") + ".projgraph/\n", encoding="utf-8")
        except OSError:
            pass


def pagerank(ids, edges, rounds=25, d=0.85):
    out = defaultdict(list)
    for s, t in edges:
        out[s].append(t)
    n = max(len(ids), 1)
    r = {i: 1.0 / n for i in ids}
    for _ in range(rounds):
        nr = {i: (1 - d) / n for i in ids}
        dangling = sum(r[i] for i in ids if not out[i])
        for i in ids:
            if out[i]:
                share = d * r[i] / len(out[i])
                for t in out[i]:
                    nr[t] += share
            nr[i] += d * dangling / n
        r = nr
    top = max(r.values()) if r else 1.0
    return {i: round(v / top, 4) for i, v in r.items()}


def find_cycles(ids, edges, limit=10):
    adj = defaultdict(list)
    for s, t in edges:
        adj[s].append(t)
    color, stack, cycles = {}, [], []

    def dfs(u):
        color[u] = 1
        stack.append(u)
        for v in adj[u]:
            if len(cycles) >= limit:
                break
            if color.get(v) == 1:
                cycles.append(stack[stack.index(v):] + [v])
            elif v not in color:
                dfs(v)
        stack.pop()
        color[u] = 2

    sys.setrecursionlimit(10000)
    for i in ids:
        if i not in color and len(cycles) < limit:
            dfs(i)
    return cycles


def build(root: Path, outdir: Path, force=False):
    outdir.mkdir(parents=True, exist_ok=True)
    exclude_output(root, outdir)
    cache_path = outdir / "cache.json"
    cache = {}
    if cache_path.exists() and not force:
        try:
            c = json.loads(cache_path.read_text(encoding="utf-8"))
            if c.get("version") == VERSION:
                cache = c.get("files", {})
        except (OSError, ValueError):
            cache = {}
    files, big = list_files(root)
    fset = set(files)
    ts_alias = load_ts_aliases(root)
    parsed, reused, reparsed = {}, 0, 0
    for rel in files:
        full = root / rel
        st = full.stat()
        ent = cache.get(rel)
        if ent and ent["mtime"] == st.st_mtime_ns and ent["size"] == st.st_size:
            parsed[rel] = ent
            reused += 1
            continue
        raw = full.read_bytes()
        h = hashlib.sha256(raw).hexdigest()[:16]
        if ent and ent["hash"] == h:
            ent["mtime"], ent["size"] = st.st_mtime_ns, st.st_size
            parsed[rel] = ent
            reused += 1
            continue
        text = raw.decode("utf-8", "replace")
        lang = LANG[full.suffix.lower()]
        info = PARSERS.get(lang, lambda t: {"summary": "", "symbols": [], "raw_imports": []})(text)
        parsed[rel] = {
            "hash": h, "mtime": st.st_mtime_ns, "size": st.st_size, "lang": lang,
            "lines": text.count("\n") + 1, "summary": info["summary"], "symbols": info["symbols"],
            "raw_imports": info["raw_imports"], "terms": top_terms(text),
        }
        reparsed += 1
    nodes, edges = [], []
    for rel in files:
        p = parsed[rel]
        targets, ext = set(), set()
        for imp in p["raw_imports"]:
            if p["lang"] == "python":
                targets |= resolve_python(imp, rel, fset)
            else:
                targets |= resolve_spec(imp["spec"], rel, fset, plain_relative=(p["lang"] == "md"), ts_alias=ts_alias)
            e = external_name(imp)
            if e and not (p["lang"] == "md"):
                ext.add(e)
        base = Path(rel).name
        stem = re.sub(r"(^test_|_test$|\.test$|\.spec$)", "", Path(rel).stem.replace(".test", "").replace(".spec", ""))
        if re.search(r"(^test_|_test\.py$|\.test\.|\.spec\.)", base):
            for other in files:
                if other != rel and Path(other).stem == stem and "test" not in Path(other).name:
                    edges.append({"s": rel, "t": other, "kind": "tests"})
        for t in sorted(targets):
            edges.append({"s": rel, "t": t, "kind": "import"})
        nodes.append({
            "id": rel, "dir": str(Path(rel).parent).replace("\\", "/"), "lang": p["lang"], "size": p["size"],
            "lines": p["lines"], "summary": p["summary"], "symbols": p["symbols"], "external": sorted(ext)[:30],
            "terms": p["terms"],
        })
    uniq = {(e["s"], e["t"], e["kind"]): e for e in edges}
    edges = list(uniq.values())
    imp_edges = [(e["s"], e["t"]) for e in edges if e["kind"] == "import"]
    rank = pagerank([n["id"] for n in nodes], imp_edges)
    indeg, outdeg = Counter(t for _, t in imp_edges), Counter(s for s, _ in imp_edges)
    for n in nodes:
        n["rank"], n["in"], n["out"] = rank[n["id"]], indeg[n["id"]], outdeg[n["id"]]
    graph = {
        "version": VERSION, "root": str(root), "name": root.name, "built_at": int(time.time()),
        "nodes": nodes, "edges": edges,
        "stats": {"files": len(nodes), "edges": len(edges), "reused": reused, "reparsed": reparsed},
        "skipped_big": big[:20],
    }
    cache_path.write_text(json.dumps({"version": VERSION, "files": parsed}, ensure_ascii=False), encoding="utf-8")
    (outdir / "graph.json").write_text(json.dumps(graph, ensure_ascii=False), encoding="utf-8")
    return graph


def load(root: Path, outdir: Path):
    gp = outdir / "graph.json"
    if not gp.exists():
        return build(root, outdir)
    g = json.loads(gp.read_text(encoding="utf-8"))
    if g.get("version") != VERSION:
        return build(root, outdir)
    return g


# --------------------------------------------------------------------------- query

def tokens_of(text: str):
    out = []
    for w in re.findall(r"[^\W\d_]\w+", text, flags=re.UNICODE):
        for part in split_ident(w):
            if len(part) >= 2 and part not in STOP:
                out.append(part)
    return out


def load_aliases(outdir: Path):
    p = outdir / "aliases.json"
    try:
        raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        raw = {}
    return {fold(k): [fold(v) for v in vs] for k, vs in raw.items() if isinstance(vs, list)}


def vocabulary(graph):
    v = set()
    for n in graph["nodes"]:
        v |= set(n["terms"]) | set(tokens_of(n["id"])) | {t for sy in n["symbols"] for t in tokens_of(sy["name"])}
        v |= set(tokens_of(n["summary"]))
    return v


def unmatched_terms(graph, text, aliases=None):
    """Query words that appear nowhere in the code or docs, even through aliases: they need an alias."""
    vocab = vocabulary(graph)
    amap = {fold(k): [fold(x) for x in vs] for k, vs in TR_EN.items()}
    amap.update(aliases or {})
    out = []
    for t in dict.fromkeys(tokens_of(text)):
        if t in vocab or any(a in vocab for a in amap.get(t, [])):
            continue
        out.append(t)
    return out


def query(graph, text: str, budget: int = 6000, top: int = 12, hops: int = 1, aliases=None):
    base = tokens_of(text)
    if not base:
        return []
    amap = {fold(k): [fold(v) for v in vs] for k, vs in TR_EN.items()}
    amap.update(aliases or {})
    termw = {}
    for t in base:
        termw[t] = 1.0
    for t in base:
        for a in amap.get(t, []):
            termw.setdefault(a, 0.8)
    terms = list(termw)
    nodes = {n["id"]: n for n in graph["nodes"]}
    df = Counter()
    for n in nodes.values():
        bag = set(n["terms"]) | set(tokens_of(n["id"])) | {t for s in n["symbols"] for t in tokens_of(s["name"])}
        for t in terms:
            if t in bag:
                df[t] += 1
    N = max(len(nodes), 1)
    score, why = {}, defaultdict(list)
    for n in nodes.values():
        s = 0.0
        pathtok, symtok = set(tokens_of(n["id"])), defaultdict(list)
        for sy in n["symbols"]:
            for t in tokens_of(sy["name"]):
                symtok[t].append(sy["name"])
        sumtok, bag = set(tokens_of(n["summary"])), set(n["terms"])
        for t in terms:
            w = termw[t]
            idf = 1.0 + (N / (1 + df[t])) ** 0.5 / 4
            if t in pathtok:
                s += 3 * idf * w
                why[n["id"]].append("yol:" + t)
            if t in symtok:
                s += 2 * idf * w
                why[n["id"]].append("sembol:" + symtok[t][0][:40])
            if t in sumtok:
                s += 1.5 * idf * w
            if t in bag:
                s += 1 * idf * w
        if s:
            doc = 0.45 if n["lang"] == "md" else 1.0  # prose should not outrank the code it describes
            if re.search(r"(^|/)(tests?|__tests__)/|(^|/)test_|_test\.|\.test\.|\.spec\.", n["id"]):
                doc *= 0.7  # the code under test should come before its tests
            score[n["id"]] = s * doc * (1 + 0.5 * n["rank"])
    if not score:
        return []
    nb = defaultdict(set)
    for e in graph["edges"]:
        nb[e["s"]].add(e["t"])
        nb[e["t"]].add(e["s"])
    # keep the list balanced: prose (docs) may take at most 40% of the seed slots
    ordered = sorted(score, key=score.get, reverse=True)
    doc_cap = max(1, int(top * 0.4))
    seeds, docs = [], 0
    for i in ordered:
        is_doc = nodes[i]["lang"] == "md"
        if is_doc and docs >= doc_cap:
            continue
        docs += is_doc
        seeds.append(i)
        if len(seeds) >= top:
            break
    final = {i: score[i] for i in seeds}
    frontier, decay = list(seeds), 0.4
    for _ in range(hops):
        nxt = []
        for i in frontier:
            for j in nb[i]:
                v = final[i] * decay
                if j not in final or final[j] < v:
                    if j not in final:
                        why[j].append("komşu:" + i.split("/")[-1])
                    final[j] = max(final.get(j, 0), v)
                    nxt.append(j)
        frontier, decay = nxt, decay * 0.5
    ranked = sorted(final, key=final.get, reverse=True)
    out, used, skipped = [], 0, []
    for i in ranked:
        n = nodes[i]
        tok = max(n["size"] // 4, 1)
        if used + tok > budget and out:
            skipped.append({"file": i, "score": round(final[i], 2), "tokens": tok, "skipped": True})
            continue
        used += tok
        syms = [s for s in n["symbols"] if any(t in set(tokens_of(s["name"])) for t in terms)] or n["symbols"][:4]
        out.append({
            "file": i, "score": round(final[i], 2), "tokens": tok, "why": why[i][:4], "summary": n["summary"],
            "symbols": [{"name": s["name"], "line": s["line"]} for s in syms[:5]],
            "imports": sorted(e["t"] for e in graph["edges"] if e["s"] == i and e["kind"] == "import")[:6],
            "imported_by": sorted(e["s"] for e in graph["edges"] if e["t"] == i and e["kind"] == "import")[:6],
        })
    return out + skipped[:6]


# --------------------------------------------------------------------------- html

def write_html(graph, path: Path):
    tpl = (Path(__file__).parent / "viewer.html").read_text(encoding="utf-8")
    slim = {
        "name": graph["name"], "built_at": graph["built_at"], "stats": graph["stats"],
        "nodes": [{k: n[k] for k in ("id", "dir", "lang", "size", "lines", "summary", "rank", "in", "out", "external")}
                  | {"symbols": n["symbols"][:14]} for n in graph["nodes"]],
        "edges": [[e["s"], e["t"], e["kind"]] for e in graph["edges"]],
    }
    data = json.dumps(slim, ensure_ascii=False).replace("</", "<\\/")
    path.write_text(tpl.replace("/*__DATA__*/null", data), encoding="utf-8")


# --------------------------------------------------------------------------- cli

def main(argv=None):
    ap = argparse.ArgumentParser(prog="projgraph", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("build", "stats", "html"):
        p = sub.add_parser(name)
        p.add_argument("path", nargs="?", default=".")
        if name == "build":
            p.add_argument("--force", action="store_true", help="ignore the cache")
        if name == "html":
            p.add_argument("--open", action="store_true")
    q = sub.add_parser("query")
    q.add_argument("text")
    q.add_argument("--path", default=".")
    q.add_argument("--budget", type=int, default=6000, help="token budget for the file list")
    q.add_argument("--top", type=int, default=12)
    q.add_argument("--hops", type=int, default=1)
    q.add_argument("--json", action="store_true")
    nb = sub.add_parser("neighbors")
    nb.add_argument("file")
    nb.add_argument("--path", default=".")
    a = ap.parse_args(argv)
    root = Path(getattr(a, "path", ".")).resolve()
    outdir = root / ".projgraph"
    if a.cmd == "build":
        g = build(root, outdir, a.force)
        s = g["stats"]
        print(f"projgraph: {s['files']} dosya, {s['edges']} kenar (önbellekten {s['reused']}, yeniden okunan {s['reparsed']}) -> {outdir}/graph.json")
    elif a.cmd == "query":
        g = build(root, outdir)  # incremental: cheap when nothing changed
        aliases = load_aliases(outdir)
        res = query(g, a.text, a.budget, a.top, a.hops, aliases)
        miss = unmatched_terms(g, a.text, aliases)
        if a.json:
            print(json.dumps({"results": res, "unmatched_terms": miss}, ensure_ascii=False, indent=1))
        elif not res:
            print("eşleşen dosya yok" + (f"; kodda ve dokümanlarda geçmeyen kelimeler: {', '.join(miss)} (aliases.json'a ekle)" if miss else ""))
        else:
            kept = [r for r in res if not r.get("skipped")]
            over = [r for r in res if r.get("skipped")]
            tot = sum(r["tokens"] for r in kept)
            print(f"# {len(kept)} dosya, ~{tot} token (bütçe {a.budget}). Önce bunları oku, sonra gerekirse genişlet.\n")
            for r in kept:
                print(f"{r['file']}  [skor {r['score']}, ~{r['tokens']} tok]  {' | '.join(r['why'])}")
                if r["summary"]:
                    print(f"    {r['summary']}")
                if r["symbols"]:
                    print("    semboller: " + ", ".join(f"{s['name']}:{s['line']}" for s in r["symbols"]))
                if r["imports"]:
                    print("    içe alır: " + ", ".join(r["imports"]))
                if r["imported_by"]:
                    print("    içe alanlar: " + ", ".join(r["imported_by"]))
            if miss:
                print(f"\nuyarı: bu kelimeler kodda ve dokümanlarda hiç geçmiyor, sonuçlara katkıları yok: {', '.join(miss)}. "
                      f"Karşılığı olan kod terimini `{outdir}/aliases.json` içine ekle, örnek: {{\"{miss[0]}\": [\"kodda_geçen_isim\"]}}")
            if over:
                print("\nbütçeye sığmadı (gerekirse sembol satırlarıyla kısmen oku): " + ", ".join(f"{r['file']} (~{r['tokens']} tok)" for r in over))
    elif a.cmd == "neighbors":
        g = load(root, outdir)
        f = a.file.replace(os.sep, "/")
        ids = {n["id"] for n in g["nodes"]}
        if f not in ids:
            cand = [i for i in ids if i.endswith(f)]
            if len(cand) != 1:
                sys.exit(f"dosya bulunamadı ya da belirsiz: {f} {cand[:5]}")
            f = cand[0]
        print(f"{f}")
        print("  içe alır:   " + (", ".join(sorted(e['t'] for e in g['edges'] if e['s'] == f and e['kind'] == 'import')) or "-"))
        print("  içe alanlar: " + (", ".join(sorted(e['s'] for e in g['edges'] if e['t'] == f and e['kind'] == 'import')) or "-"))
        print("  testleri:   " + (", ".join(sorted(e['s'] for e in g['edges'] if e['t'] == f and e['kind'] == 'tests')) or "-"))
    elif a.cmd == "stats":
        g = load(root, outdir)
        ns = g["nodes"]
        print(f"{g['name']}: {len(ns)} dosya, {len(g['edges'])} kenar")
        by = Counter(n["lang"] for n in ns)
        print("diller: " + ", ".join(f"{k} {v}" for k, v in by.most_common()))
        print("merkezler (PageRank):")
        for n in sorted(ns, key=lambda n: -n["rank"])[:8]:
            print(f"  {n['rank']:.2f}  {n['id']}  (içe alanlar {n['in']})")
        cyc = find_cycles([n["id"] for n in ns], [(e["s"], e["t"]) for e in g["edges"] if e["kind"] == "import"])
        print(f"döngüsel bağımlılık: {len(cyc)}" + ("" if not cyc else "  örnek: " + " -> ".join(cyc[0])))
        orphans = [n["id"] for n in ns if n["in"] == 0 and n["out"] == 0 and n["lang"] != "md"]
        if g.get("skipped_big"):
            print(f"çok büyük olduğu için atlanan dosya: {len(g['skipped_big'])}  " + ", ".join(f"{x['file']} ({x['bytes'] // 1024} KB)" for x in g["skipped_big"][:4]))
        print(f"bağlantısız kod dosyası: {len(orphans)}" + ("" if not orphans else "  " + ", ".join(orphans[:6])))
    elif a.cmd == "html":
        g = build(root, outdir)
        out = outdir / "graph.html"
        write_html(g, out)
        print(f"projgraph: {out}")
        if a.open:
            webbrowser.open(out.as_uri())


if __name__ == "__main__":
    main()
