#!/usr/bin/env python3
"""
excision_miner.py — mine test-anchored excision candidates (strategy: excision).

Excision is the highest-fidelity, most contamination-safe task type: find a
self-contained code unit (function / method / class) that the repo's OWN tests
already exercise, excise its implementation, and have the agent reconstruct it
against those native tests. The golden solution is the original impl at HEAD, so
there is nothing to author and nothing to leak.

Language coverage is uniform via **tree-sitter** (tree_sitter_language_pack), not
Python's `ast`, so one engine handles Python, JavaScript, TypeScript/TSX, Go,
Ruby, Java, Rust, C and C++ behind the same `Candidate` schema. Each language
supplies a small table entry (unit node types, the `name`/`body` fields, a
not-implemented stub, test-file globs, an assertion pattern, and a red->green
runner). Adding a language is a table row, not new code.

The miner runs at two depths in one pass:

  1. Static nominate (all units, all languages). Parse every source file, walk the
     tree to enumerate self-contained units, map each to the test file(s) that
     reference its symbol, and score excision scope (unit LOC -> difficulty band)
     and test density (assertion count -> anchor breadth). One Candidate per unit.

  2. True red->green verify (top-N, --verify-top). For the highest-scoring
     nominees with a mapped test in a language that has a runner: confirm that
     nominee's OWN mapped tests are GREEN as-is, excise the body (replace with the
     language's not-implemented stub, keeping the signature), and run them again
     expecting RED. Green-then-red is a genuine anchor and sets
     test_anchor.red_green_verified. This is a per-candidate question only.

     This happens in a THROWAWAY `git worktree` checkout of HEAD, never in the
     user's working tree. An earlier version edited the real source file and
     restored it in a `finally`, which is fine until the process is killed or the
     harness times out mid-run — and since --verify-top defaults to 8, that ran by
     default. A worktree makes the guarantee structural rather than best-effort.
     Dependency directories (node_modules, .venv, vendor, …) are symlinked in so a
     fresh checkout can still run the suite.

Red->green needs the repo's own test env (deps installed, runner on PATH); the
Modal harness installs deps best-effort before calling this miner. When a runner
or its deps are missing, or the mapped tests aren't green to begin with, the unit
degrades to nominate-only (still counted, just not red_green_verified) and the
reason is logged.

  3. Repo testability probe (once per run, `env_probe`). Separately from the
     per-nominee check above, the repo's OWN suite is run repo-wide inside the same
     worktree. This is the skill's only measured evidence for
     inventory_report.py's buildable/testable hard gate, which previously had no
     producer at all.

     It is deliberately NOT inferred from a nominee's mapped tests, and it does not
     depend on whether any nominee qualified for red->green. The gate makes a claim
     about the whole repo and its consequence is total (yield_capacity forced to 0),
     so one flaky or pre-existing failure in one mapped file must not be allowed to
     wipe out an otherwise good repo.

     `green_at_head` is tri-state, and only a definite `False` gates:
       True   suite ran and passed
       False  suite ran and FAILED           -> gates; the repo needs repair first
       None   missing runner, timeout, or no tests collected -> UNKNOWN, never gates
     The unknowns are facts about our harness or about the repo simply having no
     tests, neither of which is something to repair.

     Every language present is probed before answering (an absent Python runner must
     not report unknown when Go would have run fine), ranked green > red > unknown
     with the losing verdicts named in the note. Only languages actually present are
     probed — firing all nine runners at a one-language repo made the unrelated
     runners' "nothing configured" exits look like a red suite.

CLI: python excision_miner.py <repo> [--verify-top N] [--test-cmd CMD]
                                      [--langs a,b,..] [--max-nominees N] [--out PATH]
Output: JSON {strategy, repo, candidates:[…], env_probe:{…}, notes} to stdout
(and --out if given). Reads no secrets — excision is deterministic and needs no
API keys.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import candidates as cand

# Installed-dependency paths a fresh worktree won't have but the suite needs (dirs and
# a couple of lockfiles). Symlinked, not copied — this runs per repo, not per nominee.
_DEP_PATHS = ("node_modules", ".venv", "venv", "vendor", ".bundle", "target",
              ".yarn", ".pnp.cjs", "Gemfile.lock")

try:
    from tree_sitter_language_pack import get_parser
    _TS_OK = True
    _TS_ERR = ""
except Exception as e:  # noqa: BLE001 — degrade cleanly if the grammar pack is absent
    _TS_OK = False
    _TS_ERR = repr(e)

_SKIP_DIRS = {".git", ".hg", ".svn", ".tox", ".venv", "venv", "env", "node_modules",
              "__pycache__", "build", "dist", "target", "vendor", ".eggs",
              ".mypy_cache", ".pytest_cache", ".next", ".gradle", "bin", "obj",
              "third_party", "external", "Pods", "DerivedData"}

# Line-comment prefixes for logic-density (per language family; good enough).
_COMMENT_PREFIXES = ("#", "//", "/*", "*", "--")

# run_tests' sentinel for "the suite did not finish", kept distinct from a real
# non-zero exit so a timeout is never mistaken for a failing suite.
_TIMEOUT_RC = -1

# Exit codes meaning "no tests were collected", per runner. pytest reserves 5 for it;
# `go test ./...` exits 0 with "no test files". The JS/Ruby runners don't distinguish
# it from a failure, so an untested repo there still reads as red — a known gap.
_NO_TESTS_RC = {"python": 5}


@dataclass
class LangSpec:
    ts_name: str                       # tree_sitter_language_pack grammar name
    exts: set                          # source-file suffixes
    func_types: set                    # tree-sitter node types that are functions/methods
    class_types: set                   # node types that open a class/module scope
    braced: bool                       # True: body node includes { } ; False: suite-style
    stub_stmt: str                     # not-implemented statement (no braces)
    test_globs: tuple                  # regexes on the basename marking a test file
    test_dirs: tuple                   # path segments marking a test tree
    assert_re: str                     # regex counting assertions in a test file
    nondet_re: str                     # tokens making a test non-deterministic
    net_re: str                        # tokens making a test require network
    runner: str                        # "python"|"jsts"|"go"|"ruby"|"" (""=nominate-only)
    name_field: str = "name"
    body_field: str = "body"


def _js(ext, ts):
    return LangSpec(
        ts_name=ts, exts={ext},
        func_types={"function_declaration", "generator_function_declaration",
                    "method_definition"},
        class_types={"class_declaration"},
        braced=True, stub_stmt="throw new Error('NotImplementedError');",
        test_globs=(r"\.test\.", r"\.spec\.", r"[._-]test$", r"[._-]spec$"),
        test_dirs=("test", "tests", "__tests__", "spec"),
        assert_re=r"\b(expect|assert|should|t\.(is|deepEqual|truthy))\s*\(",
        nondet_re=r"\b(Date\.now|Math\.random|new Date\(|setTimeout|performance\.now)\b",
        net_re=r"\b(fetch\(|axios|http\.|https\.|XMLHttpRequest|WebSocket|net\.)\b",
        runner="jsts",
    )


LANGS: dict[str, LangSpec] = {
    "python": LangSpec(
        ts_name="python", exts={".py"},
        func_types={"function_definition"}, class_types={"class_definition"},
        braced=False, stub_stmt="raise NotImplementedError",
        test_globs=(r"^test_.*\.py$", r".*_test\.py$"),
        test_dirs=("test", "tests"),
        assert_re=r"(\bassert\b|self\.assert\w+\s*\(|pytest\.raises)",
        nondet_re=r"\b(time\.|datetime\.now|random\.|uuid\.)",
        net_re=r"\b(requests\.|urllib|httpx|aiohttp|socket\.|http\.client)",
        runner="python",
    ),
    "go": LangSpec(
        ts_name="go", exts={".go"},
        func_types={"function_declaration", "method_declaration"}, class_types=set(),
        braced=True, stub_stmt='panic("not implemented")',
        test_globs=(r".*_test\.go$",), test_dirs=(),
        assert_re=r"\b(t\.(Error|Errorf|Fatal|Fatalf)|assert\.|require\.)",
        nondet_re=r"\b(time\.Now|rand\.|uuid\.)",
        net_re=r"\b(http\.|net\.|url\.)",
        runner="go",
    ),
    "ruby": LangSpec(
        ts_name="ruby", exts={".rb"},
        func_types={"method", "singleton_method"}, class_types={"class", "module"},
        braced=False, stub_stmt="raise NotImplementedError",
        test_globs=(r".*_test\.rb$", r".*_spec\.rb$"),
        test_dirs=("test", "tests", "spec"),
        assert_re=r"(\bassert\w*\b|\bexpect\s*\(|\.to\s+|\.should\b)",
        nondet_re=r"\b(Time\.(now|new)|rand\b|SecureRandom|Date\.today)",
        net_re=r"\b(Net::|open-uri|HTTParty|Faraday|RestClient)",
        runner="ruby",
    ),
    "java": LangSpec(
        ts_name="java", exts={".java"},
        func_types={"method_declaration"}, class_types={"class_declaration"},
        braced=True, stub_stmt="throw new UnsupportedOperationException();",
        test_globs=(r".*Test\.java$", r"^Test.*\.java$", r".*Tests\.java$"),
        test_dirs=("test", "tests"),
        assert_re=r"\b(assert\w*|Assert\.|assertThat|verify)\s*\(",
        nondet_re=r"\b(System\.currentTimeMillis|new Date|Math\.random|Random\()",
        net_re=r"\b(HttpClient|URLConnection|Socket|OkHttp)",
        runner="",  # mvn/gradle too heavy for red->green here; nominate only
    ),
    "rust": LangSpec(
        ts_name="rust", exts={".rs"},
        func_types={"function_item"}, class_types={"impl_item", "mod_item"},
        braced=True, stub_stmt="unimplemented!()",
        test_globs=(r".*_test\.rs$", r"^tests?\.rs$"), test_dirs=("tests",),
        assert_re=r"\bassert(_eq|_ne)?!\s*\(",
        nondet_re=r"\b(Instant::now|SystemTime::now|rand::)",
        net_re=r"\b(reqwest|hyper|TcpStream|std::net)",
        runner="",  # cargo build/test too heavy by default; nominate only
    ),
    "c": LangSpec(
        ts_name="c", exts={".c", ".h"},
        func_types={"function_definition"}, class_types=set(),
        braced=True, stub_stmt="return 0; /* not implemented */",
        test_globs=(r".*_test\.c$", r"^test_.*\.c$"), test_dirs=("test", "tests"),
        assert_re=r"\b(assert|EXPECT_|ASSERT_|ck_assert)\w*\s*\(",
        nondet_re=r"\b(time\(|rand\(|clock\()",
        net_re=r"\b(socket\(|connect\(|recv\()",
        runner="",
    ),
    "cpp": LangSpec(
        ts_name="cpp", exts={".cc", ".cpp", ".cxx", ".hpp"},
        func_types={"function_definition"}, class_types={"class_specifier"},
        braced=True, stub_stmt='throw std::runtime_error("not implemented");',
        test_globs=(r".*_test\.(cc|cpp)$", r"^test_.*\.(cc|cpp)$"),
        test_dirs=("test", "tests"),
        assert_re=r"\b(EXPECT_|ASSERT_|CHECK|REQUIRE)\w*\s*\(",
        nondet_re=r"\b(std::chrono|rand\(|std::random)",
        net_re=r"\b(socket|boost::asio)",
        runner="",
    ),
}
# TypeScript/JS variants share the JS grammar family with distinct tree-sitter names.
LANGS["javascript"] = _js(".js", "javascript")
LANGS["jsx"] = _js(".jsx", "javascript")
LANGS["mjs"] = _js(".mjs", "javascript")
LANGS["typescript"] = _js(".ts", "typescript")
LANGS["tsx"] = _js(".tsx", "tsx")

_EXT_TO_LANG: dict[str, str] = {}
for _lname, _spec in LANGS.items():
    for _e in _spec.exts:
        _EXT_TO_LANG[_e] = _lname


@dataclass
class TestFile:
    relpath: str
    text: str
    assert_count: int


@dataclass
class Nominee:
    lang: str
    abspath: Path
    relpath: str
    symbol: str
    kind: str
    body_start: int          # byte offset of the body node
    body_end: int
    body_col: int            # indentation column of the body (suite languages)
    loc: int
    test_files: list
    assertion_count: int
    candidate: cand.Candidate


def git_head(repo: Path) -> str:
    proc = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def iter_source_files(repo: Path, langs: set):
    for path in repo.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(repo)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        lang = _EXT_TO_LANG.get(path.suffix)
        if lang and lang in langs:
            yield path, "/".join(rel.parts), lang


def is_test_path(relpath: str, spec: LangSpec) -> bool:
    parts = relpath.split("/")
    name = parts[-1]
    if any(re.search(g, name) for g in spec.test_globs):
        return True
    return any(p in spec.test_dirs for p in parts[:-1])


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def logic_density(text_lines: list, start_row: int, end_row: int) -> float:
    span = text_lines[start_row:end_row + 1]
    if not span:
        return 0.0
    real = sum(1 for ln in span
               if ln.strip() and not ln.strip().startswith(_COMMENT_PREFIXES))
    return round(real / len(span), 3)


def map_tests(name: str, test_files: list) -> list:
    if not name:
        return []
    pattern = re.compile(r"\b" + re.escape(name) + r"\b")
    return [tf for tf in test_files if pattern.search(tf.text)]


def load_test_files(repo: Path, lang: str, spec: LangSpec) -> list:
    out = []
    for path, rel, ln in iter_source_files(repo, {lang}):
        if not is_test_path(rel, spec):
            continue
        text = _read(path).decode("utf-8", "replace")
        out.append(TestFile(rel, text, len(re.findall(spec.assert_re, text))))
    return out


def _field(node, name: str):
    try:
        return node.child_by_field_name(name)
    except Exception:  # noqa: BLE001
        return None


def _node_name(node, spec: LangSpec) -> str:
    n = _field(node, spec.name_field)
    if n is not None and n.text:
        return n.text.decode("utf-8", "replace")
    # Ruby singleton_method / some grammars expose the name differently; best-effort.
    for c in node.children:
        if c.type in ("identifier", "constant", "property_identifier",
                      "field_identifier", "type_identifier"):
            return c.text.decode("utf-8", "replace")
    return ""


def walk_units(node, spec: LangSpec, class_stack: list):
    """Yield (unit_node, symbol, kind) for functions/methods/classes, tracking
    enclosing class/module names for method qualification."""
    for child in node.children:
        if child.type in spec.class_types:
            cname = _node_name(child, spec)
            if cname:
                yield child, ".".join(class_stack + [cname]), "class"
            yield from walk_units(child, spec, class_stack + ([cname] if cname else []))
        elif child.type in spec.func_types:
            fname = _node_name(child, spec)
            kind = "method" if class_stack else "function"
            symbol = ".".join(class_stack + [fname]) if fname else ""
            if symbol:
                yield child, symbol, kind
            yield from walk_units(child, spec, class_stack)  # nested funcs
        else:
            yield from walk_units(child, spec, class_stack)


def nominate(repo: Path, langs: set, repo_id: str, head_sha: str, max_nominees: int):
    nominees, scanned, notes = [], 0, []
    parsers: dict = {}
    tests_by_lang: dict = {}
    for lang in langs:
        spec = LANGS[lang]
        if spec.ts_name not in parsers:
            try:
                parsers[spec.ts_name] = get_parser(spec.ts_name)
            except Exception as e:  # noqa: BLE001
                notes.append(f"{lang}: parser unavailable ({e!r})")
                continue
        tests_by_lang[lang] = load_test_files(repo, lang, spec)

    for path, rel, lang in iter_source_files(repo, langs):
        spec = LANGS[lang]
        if spec.ts_name not in parsers or is_test_path(rel, spec):
            continue
        raw = _read(path)
        if not raw:
            continue
        try:
            tree = parsers[spec.ts_name].parse(raw)
        except Exception:  # noqa: BLE001
            continue
        text_lines = raw.decode("utf-8", "replace").splitlines()
        subsystem = rel.split("/")[0] if "/" in rel else lang
        for node, symbol, kind in walk_units(tree.root_node, spec, []):
            scanned += 1
            body = _field(node, spec.body_field)
            if body is None:
                continue
            loc = node.end_point[0] - node.start_point[0] + 1
            if loc < 3:  # nothing meaningful to excise
                continue
            simple = symbol.rsplit(".", 1)[-1]
            mapped = map_tests(simple, tests_by_lang.get(lang, []))
            assertion_count = sum(tf.assert_count for tf in mapped)
            mapped_text = "\n".join(tf.text for tf in mapped)
            deterministic = bool(mapped) and not re.search(spec.nondet_re, mapped_text)
            offline = bool(mapped) and not re.search(spec.net_re, mapped_text)
            breadth = min(1.0, assertion_count / 10.0)
            density = logic_density(text_lines, node.start_point[0], node.end_point[0])

            c = cand.Candidate(
                strategy="excision",
                source_commit_shas=[head_sha] if head_sha else [],
                locus=cand.Locus(files=[rel], symbols=[f"{lang}:{symbol}"],
                                 subsystems=[subsystem]),
                difficulty=cand.DifficultySignals(
                    complexity=cand.band_for(loc), logic_density=density, n_subsystems=1,
                    true_loc=loc, excision_scope_loc=loc, est_tokens=loc * 8),
                test_anchor=cand.TestAnchor(
                    test_files=[tf.relpath for tf in mapped],
                    assertion_count=assertion_count, deterministic=deterministic,
                    offline=offline, breadth=round(breadth, 3)),
                why_interesting=(
                    f"[{lang}] excise {kind} '{symbol}' ({loc} LOC, {cand.band_for(loc)}); "
                    f"{len(mapped)} native test file(s), {assertion_count} assertions"),
                provenance={"repo": repo_id, "head_sha": head_sha, "mined_from": "HEAD",
                            "language": lang},
                candidate_id=cand.make_candidate_id("excision", [head_sha],
                                                    [f"{rel}::{lang}:{symbol}"]),
            )
            nominees.append(Nominee(
                lang=lang, abspath=path, relpath=rel, symbol=symbol, kind=kind,
                body_start=body.start_byte, body_end=body.end_byte,
                body_col=body.start_point[1], loc=loc, test_files=mapped,
                assertion_count=assertion_count, candidate=c))
            if len(nominees) >= max_nominees:
                notes.append(f"nominee cap {max_nominees} hit; further units not emitted")
                return nominees, scanned, notes
    return nominees, scanned, notes


def excise_bytes(nom: Nominee, raw: bytes) -> bytes:
    spec = LANGS[nom.lang]
    if spec.braced:
        replacement = ("{ " + spec.stub_stmt + " }").encode()
    else:
        indent = (" " * nom.body_col).encode()
        replacement = indent + spec.stub_stmt.encode()
    return raw[:nom.body_start] + replacement + raw[nom.body_end:]


def build_test_cmd(lang: str, files: list, repo: Path, custom: str) -> list | None:
    """The command to run `files`, or — with `files` empty — the repo's whole suite.

    Two callers need the same runner table for different questions: a nominee's own
    mapped tests (can this unit be anchored?) and the entire suite (is this repo
    testable at HEAD?). Every branch below already interpolates `files`, so the
    repo-wide form falls out of passing none."""
    if custom:
        return shlex.split(custom) + files
    spec = LANGS[lang]
    if spec.runner == "python":
        # `python -m pytest` with pytest absent exits 1 — indistinguishable from a
        # failing suite, and run_tests' FileNotFoundError guard never fires because the
        # interpreter itself is always found. Reporting no runner (as the ruby branch
        # already does when it can't form a real command) keeps a harness that didn't
        # install pytest from being recorded as a RED repo and hard-gated to 0.
        # find_spec, not a subprocess: the command below runs this same interpreter.
        if importlib.util.find_spec("pytest") is None:
            return None
        return [sys.executable, "-m", "pytest", "-q", *files]
    if spec.runner == "jsts":
        pkg = repo / "package.json"
        runner = "jest"
        if pkg.exists():
            blob = pkg.read_text("utf-8", "replace")
            if "vitest" in blob:
                return ["npx", "--no-install", "vitest", "run", *files]
            if "mocha" in blob and "jest" not in blob:
                return ["npx", "--no-install", "mocha", *files]
        return ["npx", "--no-install", runner, *files]
    if spec.runner == "go":
        pkgs = sorted({str(Path(f).parent) for f in files}) or ["."]
        return ["go", "test", *[f"./{p}" if p != "." else "./..." for p in pkgs]]
    if spec.runner == "ruby":
        bundled = (repo / "Gemfile").exists()
        if bundled and (any("spec" in f for f in files) or (not files and (repo / "spec").is_dir())):
            return ["bundle", "exec", "rspec", *files]
        if not files:
            # `ruby -Itest` with no file argument reads stdin instead of running a
            # suite, so there is no repo-wide form here — better to report unknown
            # than to hang on a command that was never going to test anything.
            return ["bundle", "exec", "rake", "test"] if bundled else None
        return ["ruby", "-Itest", *files]
    return None


def _emit(result: dict, out_path: str | None) -> None:
    """Print the result and, if asked, write it. Both exit paths go through here so the
    early tree-sitter-unavailable return can't forget to create the --out parent dir."""
    payload = json.dumps(result, indent=2)
    if out_path:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload)
    print(payload)


def _verdict_label(green) -> str:
    return {True: "green", False: "red"}.get(green, "unknown")


def _classify_suite(cmd: list, lang: str, rc) -> dict:
    probe = {"test_cmd": shlex.join(cmd), "scope": "repo",
             "lang": lang, "tests_ran": rc is not None}
    if rc == 0:
        return {**probe, "green_at_head": True, "note": "suite green at HEAD"}
    if rc is None:
        return {**probe, "green_at_head": None,
                "note": f"runner unavailable ({cmd[0]}); deps not installed"}
    if rc == _TIMEOUT_RC:
        return {**probe, "green_at_head": None, "note": "suite timed out; inconclusive"}
    if rc == _NO_TESTS_RC.get(_runner_of(lang)):
        # "No tests here" is not "the suite fails" — a repo with no tests has nothing to
        # repair, and reporting it as red would gate every untested repo. It just can't
        # anchor anything, which the candidates themselves already reflect.
        return {**probe, "green_at_head": None, "note": "no tests collected at HEAD"}
    return {**probe, "green_at_head": False,
            "note": f"suite RED at HEAD (rc={rc}); repo needs repair before mining"}


def _runner_of(lang: str) -> str:
    spec = LANGS.get(lang)
    return spec.runner if spec else ""


# Which verdict speaks for the repo when languages disagree. A green suite is positive
# proof the repo builds and is testable, so it outranks another language's red; a red
# suite outranks "we couldn't find out". The losing verdicts are still reported in the
# note so a mixed repo isn't silently flattened to its best case.
_VERDICT_RANK = {True: 0, False: 1, None: 2}


def langs_present(repo: Path, langs: set) -> list:
    """Languages with at least one source file in the repo."""
    return sorted({lang for _, _, lang in iter_source_files(repo, langs)})


def probe_langs_for(repo: Path, nominees: list, requested: set) -> list:
    """Languages the repo-wide probe should try.

    Deliberately independent of which nominees qualified for red->green — the probe's
    claim is about the REPO, not about whether a unit happened to be a function with
    mapped tests.

    Falls back to the languages actually PRESENT rather than to `requested`: --langs
    defaults to every supported language, and firing nine test runners at a repo that
    uses one makes the unrelated runners' "nothing configured here" exit codes look like
    a red suite — which then gates the repo."""
    return sorted({n.lang for n in nominees}) or langs_present(repo, requested)


def probe_repo_testability(work: Path, langs: list, custom_cmd: str) -> dict:
    """Run the repo's OWN suite, repo-wide, and report whether it is green at HEAD.

    This is the evidence behind inventory_report.py's buildable/testable hard gate, and
    it is deliberately separate from the per-nominee anchor check. The gate's claim is
    about the whole repo and its consequence is total (yield_capacity forced to 0), so
    it must not be inferred from one nominee's mapped test file — a single flaky or
    pre-existing failure there would wipe out an otherwise good repo.

    `green_at_head` is tri-state, and the distinction is the entire point:
        True   the suite ran and passed            -> repo is testable
        False  the suite ran and FAILED            -> gates: it needs repair before it
                                                      can be mined, and its anchors
                                                      can't be trusted meanwhile
        None   we could not find out               -> unknown, never gates
    A missing runner means our harness didn't install the deps; a timeout means we
    didn't wait long enough. Neither is a fact about the repo, and reporting either as
    False would zero the repo for our own infrastructure's shortcomings."""
    # A --test-cmd overrides the runner table, so it is one suite regardless of language.
    targets = [next(iter(langs), "")] if custom_cmd else list(langs)

    results = []
    for lang in targets:
        cmd = build_test_cmd(lang, [], work, custom_cmd)
        if cmd is None:
            continue
        results.append(_classify_suite(cmd, lang, run_tests(cmd, work)))
    if not results:
        return {}

    # Every language is tried before answering: in a polyglot repo an absent Python
    # runner must not report "unknown" when Go would have run the suite fine.
    ranked = sorted(results, key=lambda p: _VERDICT_RANK[p["green_at_head"]])
    chosen = dict(ranked[0])
    chosen["langs_probed"] = [p["lang"] for p in results]
    if len(ranked) > 1:
        others = ", ".join(f"{p['lang']}={_verdict_label(p['green_at_head'])}" for p in ranked[1:])
        chosen["note"] = f"{chosen['note']} (other languages: {others})"
    return chosen


def run_tests(cmd: list, repo: Path, timeout: int = 600):
    try:
        p = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode
    except FileNotFoundError:
        return None      # runner binary absent -> can't verify
    except subprocess.TimeoutExpired:
        return _TIMEOUT_RC


@contextlib.contextmanager
def scratch_worktree(repo: Path):
    """A throwaway `git worktree` checkout of HEAD to mutate instead of the real tree.

    Yields (path, error). On failure path is None and error says why — verification
    is skipped rather than falling back to editing the user's files, which is the
    whole point. Dep directories are symlinked in because a virgin checkout has no
    node_modules / .venv and the suite wouldn't run."""
    tmp = Path(tempfile.mkdtemp(prefix="excision-verify-"))
    work = tmp / "head"
    add = _git(repo, "worktree", "add", "--detach", str(work), "HEAD")
    if add.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        yield None, (add.stderr or "").strip()[:200] or "git worktree add failed"
        return
    try:
        for name in _DEP_PATHS:
            source, link = repo / name, work / name
            if source.exists() and not link.exists():
                with contextlib.suppress(OSError):
                    link.symlink_to(source, target_is_directory=source.is_dir())
        yield work, ""
    finally:
        _git(repo, "worktree", "remove", "--force", str(work))
        shutil.rmtree(tmp, ignore_errors=True)


def _git(repo: Path, *args: str):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=300)


def verify_nominee(nom: Nominee, work: Path, custom_cmd: str, baseline: dict) -> str:
    """Green-then-red one nominee inside the scratch worktree.

    Establishing GREEN on the nominee's own mapped tests first (cached per command) is
    both cheaper and more honest than the old excise->red->restore->green order: tests
    that were already failing can't anchor anything.

    This answers a per-CANDIDATE question only. Whether the REPO is testable is a
    separate, repo-wide measurement — see probe_repo_testability."""
    cmd = build_test_cmd(nom.lang, [tf.relpath for tf in nom.test_files], work, custom_cmd)
    if cmd is None:
        return f"{nom.symbol}: no red->green runner for {nom.lang} (nominate-only)"

    key = tuple(cmd)
    if key not in baseline:
        baseline[key] = run_tests(cmd, work)
    base_rc = baseline[key]

    if base_rc is None:
        return f"{nom.symbol}: runner unavailable ({cmd[0]}); deps not installed"
    if base_rc == _TIMEOUT_RC:
        return f"{nom.symbol}: mapped tests timed out; cannot anchor"
    if base_rc != 0:
        return f"{nom.symbol}: mapped tests not green at HEAD (rc={base_rc}); cannot anchor"

    target = work / nom.relpath
    original = _read(target)
    # Offsets were computed against the working tree; if HEAD differs there, applying
    # them would excise the wrong bytes and silently mis-verify.
    if original != _read(nom.abspath):
        return f"{nom.symbol}: working tree differs from HEAD for {nom.relpath}; skipped"

    try:
        target.write_bytes(excise_bytes(nom, original))
        red = run_tests(cmd, work)
    except OSError as e:
        return f"{nom.symbol}: excise/run error ({e})"
    finally:
        target.write_bytes(original)

    if red is None:
        return f"{nom.symbol}: runner vanished mid-verify ({cmd[0]})"
    # A hang is not evidence that removing the body broke a test. The baseline above
    # already refuses to anchor on a timeout, and this side must match: red->green is
    # the strongest anchor tier there is, so awarding it for an inconclusive run would
    # put the top of the scale behind the weakest possible evidence.
    if red == _TIMEOUT_RC:
        return f"{nom.symbol}: mapped tests timed out after excision; cannot confirm anchor"
    if red == 0:
        return f"{nom.symbol}: not anchored (tests still passed after excision)"
    nom.candidate.test_anchor.red_green_verified = True
    return f"{nom.symbol}: red->green VERIFIED ({nom.lang})"


def main() -> int:
    p = argparse.ArgumentParser(description="Mine test-anchored excision candidates (multi-language, tree-sitter).")
    p.add_argument("repo", help="Path to the git repo to mine.")
    p.add_argument("--verify-top", type=int, default=8,
                   help="Red->green verify the top-N mapped nominees (default 8; 0 to skip).")
    p.add_argument("--test-cmd", default="",
                   help="Override test command; mapped test file(s) are appended.")
    p.add_argument("--langs", default="",
                   help="Comma-separated subset of languages to mine (default: all detected).")
    p.add_argument("--max-nominees", type=int, default=5000,
                   help="Cap total nominees per repo (default 5000).")
    p.add_argument("--out", help="Also write the JSON result here.")
    args = p.parse_args()

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        p.error(f"{repo} is not a directory")
    repo_id = repo.name
    head_sha = git_head(repo)

    if not _TS_OK:
        result = {"strategy": "excision", "repo": repo_id, "candidates": [],
                  "notes": f"tree-sitter unavailable: {_TS_ERR}"}
        _emit(result, args.out)
        return 0

    if args.langs:
        want = {l.strip() for l in args.langs.split(",") if l.strip()}
        langs = {l for l in LANGS if l in want}
    else:
        langs = set(LANGS)

    nominees, scanned, notes = nominate(repo, langs, repo_id, head_sha, args.max_nominees)

    verify_notes, verified = [], 0
    env_probe: dict = {}
    if args.verify_top > 0:
        ordered = sorted(
            (n for n in nominees if n.test_files and n.kind in ("function", "method")),
            key=lambda n: (n.assertion_count, n.loc), reverse=True)[:args.verify_top]
        # NOT gated on `ordered`. The repo-wide probe is the hard gate's only producer,
        # and whether any nominee happened to qualify for red->green (mapped tests, and
        # a function/method rather than a class) says nothing about whether the repo is
        # testable. Nesting it under `ordered` left the gate with no producer again on
        # any repo whose units didn't qualify.
        with scratch_worktree(repo) as (work, err):
            if work is None:
                verify_notes.append(f"verification skipped (no scratch worktree): {err}")
            else:
                # Repo-wide first: knowing the suite is red up front explains every
                # per-nominee failure that follows.
                env_probe = probe_repo_testability(
                    work, probe_langs_for(repo, nominees, langs), args.test_cmd)
                if env_probe.get("note"):
                    verify_notes.append(f"repo suite: {env_probe['note']}")
                if not ordered:
                    verify_notes.append(
                        "no mapped function/method nominees to red->green verify")
                baseline: dict = {}
                for nom in ordered:
                    verify_notes.append(verify_nominee(nom, work, args.test_cmd, baseline))
                    if nom.candidate.test_anchor.red_green_verified:
                        verified += 1

    langs_seen = sorted({n.lang for n in nominees})
    result = {
        "strategy": "excision",
        "repo": repo_id,
        "candidates": [n.candidate.to_dict() for n in nominees],
        # The only real evidence in this skill that the repo's suite runs — consumed
        # by inventory_report.py --env-fitness as the buildable/testable hard gate.
        "env_probe": env_probe,
        "notes": (
            f"languages {langs_seen}; scanned {scanned} units, nominated {len(nominees)}, "
            f"verified red->green {verified}. "
            + ("; ".join(notes + verify_notes) if (notes or verify_notes) else "no verify run")
        ),
    }
    _emit(result, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
