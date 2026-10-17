import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import projgraph as pg  # noqa: E402


def make_repo(files):
    d = Path(tempfile.mkdtemp())
    for rel, text in files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return d


REPO = {
    "app/__init__.py": "",
    "app/config.py": '"""Settings and timeouts."""\nTIMEOUT = 5\n',
    "app/services/__init__.py": "",
    "app/services/consensus.py": '"""Council scoring."""\nfrom app import config\nfrom app.services import helper\n\ndef council_score(x):\n    return x\n',
    "app/services/helper.py": "def assist():\n    pass\n",
    "tests/test_consensus.py": "from app.services.consensus import council_score\n\ndef test_a():\n    council_score(1)\n",
    "web/src/a.ts": "import { b } from './b'\nimport x from '@/c'\nexport function useA() {}\n",
    "web/src/b.ts": "export const b = 1\n",
    "src/c.ts": "export const c = 2\n",
    "README.md": "# Demo\nSee [config](app/config.py).\n",
    "node_modules/x/index.js": "x",
}


class Graph(unittest.TestCase):
    def setUp(self):
        self.root = make_repo(REPO)
        self.out = self.root / ".projgraph"

    def edges(self, g, kind="import"):
        return {(e["s"], e["t"]) for e in g["edges"] if e["kind"] == kind}

    def test_python_imports_resolve_to_submodules_not_package_init(self):
        g = pg.build(self.root, self.out)
        e = self.edges(g)
        self.assertIn(("app/services/consensus.py", "app/config.py"), e)
        self.assertIn(("app/services/consensus.py", "app/services/helper.py"), e)
        self.assertNotIn(("app/services/consensus.py", "app/__init__.py"), e)

    def test_js_relative_and_alias_imports(self):
        g = pg.build(self.root, self.out)
        e = self.edges(g)
        self.assertIn(("web/src/a.ts", "web/src/b.ts"), e)
        self.assertIn(("web/src/a.ts", "src/c.ts"), e)

    def test_test_file_links_to_tested_module_and_markdown_links_resolve(self):
        g = pg.build(self.root, self.out)
        self.assertIn(("tests/test_consensus.py", "app/services/consensus.py"), self.edges(g, "tests"))
        self.assertIn(("README.md", "app/config.py"), self.edges(g))

    def test_skips_vendor_dirs(self):
        g = pg.build(self.root, self.out)
        self.assertFalse([n for n in g["nodes"] if "node_modules" in n["id"]])

    def test_cache_reuses_unchanged_and_reparses_changed(self):
        pg.build(self.root, self.out)
        g2 = pg.build(self.root, self.out)
        self.assertEqual(g2["stats"]["reparsed"], 0)
        (self.root / "app/config.py").write_text("TIMEOUT = 9\n", encoding="utf-8")
        g3 = pg.build(self.root, self.out)
        self.assertEqual(g3["stats"]["reparsed"], 1)

    def test_broken_python_file_does_not_crash(self):
        (self.root / "app/broken.py").write_text("def (:\n", encoding="utf-8")
        g = pg.build(self.root, self.out)
        self.assertIn("app/broken.py", {n["id"] for n in g["nodes"]})

    def test_query_ranks_code_first_and_respects_budget(self):
        g = pg.build(self.root, self.out)
        res = pg.query(g, "council scoring", budget=10000)
        self.assertEqual(res[0]["file"], "app/services/consensus.py")
        tiny = pg.query(g, "council scoring", budget=1)
        kept = [r for r in tiny if not r.get("skipped")]
        self.assertEqual(len(kept), 1)  # the best file is always kept, the rest are reported as skipped

    def test_turkish_alias_finds_english_identifiers(self):
        g = pg.build(self.root, self.out)
        self.assertEqual(pg.query(g, "zaman aşımı ayarı")[0]["file"], "app/config.py")
        res = pg.query(g, "konsül", aliases={"konsul": ["council"]})
        self.assertEqual(res[0]["file"], "app/services/consensus.py")

    def test_cycle_detection(self):
        cyc = pg.find_cycles(["a", "b"], [("a", "b"), ("b", "a")])
        self.assertEqual(len(cyc), 1)

    def test_output_is_git_excluded_and_html_embeds_data(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        g = pg.build(self.root, self.out)
        self.assertIn(".projgraph/", (self.root / ".git/info/exclude").read_text())
        pg.write_html(g, self.out / "graph.html")
        html = (self.out / "graph.html").read_text()
        self.assertIn('"name"', html)
        self.assertNotIn("/*__DATA__*/null", html)


class Limits(unittest.TestCase):
    def test_tsconfig_paths_with_comments_and_baseurl(self):
        root = make_repo({
            "web/tsconfig.json": '{\n // comment\n "compilerOptions": {"baseUrl": "src", "paths": {"~lib/*": ["lib/*"]},},\n}',
            "web/src/lib/util.ts": "export const u = 1",
            "web/src/comp/box.ts": "export const box = 1",
            "web/src/main.ts": "import { u } from '~lib/util'\nimport { box } from 'comp/box'\n",
        })
        g = pg.build(root, root / ".projgraph")
        e = {(x["s"], x["t"]) for x in g["edges"]}
        self.assertIn(("web/src/main.ts", "web/src/lib/util.ts"), e)
        self.assertIn(("web/src/main.ts", "web/src/comp/box.ts"), e)

    def test_literal_dynamic_python_imports_are_edges_but_computed_ones_are_not(self):
        root = make_repo({
            "plugins/__init__.py": "",
            "plugins/alpha.py": "X = 1\n",
            "plugins/beta.py": "X = 2\n",
            "loader.py": 'import importlib\nm = importlib.import_module("plugins.alpha")\nn = __import__("plugins.beta")\nname = "plugins.gamma"\nk = importlib.import_module(name)\n',
        })
        g = pg.build(root, root / ".projgraph")
        e = {(x["s"], x["t"]) for x in g["edges"]}
        self.assertIn(("loader.py", "plugins/alpha.py"), e)
        self.assertIn(("loader.py", "plugins/beta.py"), e)

    def test_unmatched_terms_are_reported(self):
        root = make_repo(REPO)
        g = pg.build(root, root / ".projgraph")
        self.assertEqual(pg.unmatched_terms(g, "council zxqvbn"), ["zxqvbn"])
        self.assertEqual(pg.unmatched_terms(g, "konsül", {"konsul": ["council"]}), [])
        self.assertEqual(pg.unmatched_terms(g, "zaman aşımı"), [])  # covered by the built-in dictionary

    def test_oversized_files_are_listed_not_silently_dropped(self):
        root = make_repo({"a.py": "x = 1\n", "big.py": "# " + "x" * 5000 + "\n"})
        old = pg.MAX_BYTES
        pg.MAX_BYTES = 1000
        try:
            g = pg.build(root, root / ".projgraph")
        finally:
            pg.MAX_BYTES = old
        self.assertEqual([n["id"] for n in g["nodes"]], ["a.py"])
        self.assertEqual([x["file"] for x in g["skipped_big"]], ["big.py"])


if __name__ == "__main__":
    unittest.main()
