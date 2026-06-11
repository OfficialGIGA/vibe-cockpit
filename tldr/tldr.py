"""
tldr/tldr.py — Honest codebase summarizer.

Walks any repo, builds a language/size profile, extracts the import graph,
finds entrypoints, and surfaces red flags (huge files, secret-looking strings,
naming-vs-content mismatches). Built to audit unknown repos fast — the kind
where you don't trust the README.

Pure stdlib. Output: human-readable report + optional --json.

Usage:
    python tldr/tldr.py /path/to/repo
    python tldr/tldr.py /path/to/repo --json > audit.json
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

# --- Heuristics ------------------------------------------------------------
LANG_BY_EXT = {
    ".py": "Python", ".js": "JavaScript", ".ts": "TypeScript",
    ".jsx": "React", ".tsx": "React", ".rs": "Rust", ".go": "Go",
    ".sol": "Solidity", ".java": "Java", ".rb": "Ruby", ".sh": "Shell",
    ".html": "HTML", ".css": "CSS", ".toml": "Config", ".yaml": "Config",
    ".yml": "Config", ".json": "Data", ".md": "Docs", ".ipynb": "Notebook",
}
IGNORE_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
               "dist", "build", "target", ".next", ".mypy_cache"}
HUGE_FILE_LINES = 800

# Things that look like leaked secrets. Conservative to limit false positives.
SECRET_PATTERNS = [
    ("private key (hex)", re.compile(r"0x[a-fA-F0-9]{64}\b")),
    ("AWS access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("generic API key", re.compile(r"(?i)(api[_-]?key|secret|token)\s*[=:]\s*['\"][A-Za-z0-9_\-]{24,}['\"]")),
    ("OpenAI key", re.compile(r"sk-[A-Za-z0-9]{32,}")),
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----")),
]
# Words a repo name may "promise" — we check whether code backs them up.
HYPE_TERMS = ["quantum", "ai", "ml", "neural", "institutional",
              "ultimate", "omega", "sentinel"]


@dataclass
class FileInfo:
    path: str
    lang: str
    lines: int
    imports: list[str] = field(default_factory=list)
    defs: int = 0
    classes: int = 0
    is_entry: bool = False


@dataclass
class Report:
    root: str
    file_count: int = 0
    total_lines: int = 0
    by_lang: dict[str, int] = field(default_factory=dict)
    entrypoints: list[str] = field(default_factory=list)
    top_files: list[dict[str, Any]] = field(default_factory=list)
    external_deps: list[str] = field(default_factory=list)
    huge_files: list[str] = field(default_factory=list)
    secrets: list[dict[str, str]] = field(default_factory=list)
    hype_flags: list[str] = field(default_factory=list)
    has_tests: bool = False
    has_readme: bool = False


def _iter_files(root: Path):
    for p in root.rglob("*"):
        if p.is_file() and not any(d in p.parts for d in IGNORE_DIRS):
            yield p


def _py_analyze(text: str) -> tuple[list[str], int, int, bool]:
    imports: list[str] = []
    defs = classes = 0
    is_entry = "__main__" in text
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return imports, defs, classes, is_entry
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports += [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module.split(".")[0])
        elif isinstance(node, ast.FunctionDef):
            defs += 1
        elif isinstance(node, ast.ClassDef):
            classes += 1
    return imports, defs, classes, is_entry


def _scan_secrets(path: Path, text: str, out: list[dict[str, str]]) -> None:
    for label, pat in SECRET_PATTERNS:
        if pat.search(text):
            out.append({"file": str(path), "kind": label})
            break  # one flag per file is enough to warrant a look


def analyze(root: Path) -> Report:
    rep = Report(root=str(root))
    stdlib_guess = set(sys.stdlib_module_names)
    local_modules: set[str] = set()
    all_imports: Counter[str] = Counter()
    files: list[FileInfo] = []

    for p in _iter_files(root):
        ext = p.suffix.lower()
        lang = LANG_BY_EXT.get(ext)
        name = p.name.lower()
        if name in ("readme.md", "readme.rst", "readme"):
            rep.has_readme = True
        if "test" in name or "tests" in p.parts:
            rep.has_tests = True
        if lang is None:
            continue

        try:
            text = p.read_text(errors="ignore")
        except Exception:
            continue
        lines = text.count("\n") + 1
        rep.file_count += 1
        rep.total_lines += lines
        rep.by_lang[lang] = rep.by_lang.get(lang, 0) + lines

        _scan_secrets(p, text, rep.secrets)

        fi = FileInfo(path=str(p.relative_to(root)), lang=lang, lines=lines)
        if lang == "Python":
            imps, fi.defs, fi.classes, fi.is_entry = _py_analyze(text)
            fi.imports = imps
            all_imports.update(imps)
            local_modules.add(p.stem)
            if fi.is_entry:
                rep.entrypoints.append(fi.path)
        if lines >= HUGE_FILE_LINES:
            rep.huge_files.append(f"{fi.path} ({lines} lines)")
        files.append(fi)

    # External deps = imported, not stdlib, not a local module file.
    ext_deps = sorted(
        m for m in all_imports
        if m and m not in stdlib_guess and m not in local_modules
    )
    rep.external_deps = ext_deps

    rep.top_files = [
        {"path": f.path, "lines": f.lines, "lang": f.lang,
         "defs": f.defs, "classes": f.classes}
        for f in sorted(files, key=lambda f: f.lines, reverse=True)[:8]
    ]

    # Hype check: name promises a term but code never mentions it meaningfully.
    name_blob = root.name.lower()
    body_blob = " ".join(f.path for f in files).lower()
    dep_blob = " ".join(ext_deps).lower()
    for term in HYPE_TERMS:
        if term in name_blob:
            mentioned = (term in body_blob or term in dep_blob)
            if not mentioned:
                rep.hype_flags.append(
                    f"name implies '{term}' but no matching files/deps found")
    return rep


# --- Rendering -------------------------------------------------------------
def render(rep: Report) -> str:
    L = []
    bar = "─" * 56
    L.append(bar)
    L.append(f"  TLDR · {Path(rep.root).name}")
    L.append(bar)
    L.append(f"  {rep.file_count} files · {rep.total_lines:,} lines of code")
    if rep.by_lang:
        mix = ", ".join(f"{k} {v:,}"
                        for k, v in sorted(rep.by_lang.items(),
                                           key=lambda x: -x[1]))
        L.append(f"  languages: {mix}")
    L.append("")
    L.append(f"  readme: {'yes' if rep.has_readme else 'NO'}    "
             f"tests: {'yes' if rep.has_tests else 'NO'}")

    if rep.entrypoints:
        L.append("")
        L.append("  entrypoints:")
        for e in rep.entrypoints[:6]:
            L.append(f"    → {e}")

    if rep.external_deps:
        L.append("")
        L.append(f"  external deps ({len(rep.external_deps)}): "
                 + ", ".join(rep.external_deps[:18])
                 + (" …" if len(rep.external_deps) > 18 else ""))

    if rep.top_files:
        L.append("")
        L.append("  largest files:")
        for f in rep.top_files:
            L.append(f"    {f['lines']:>5}  {f['path']}")

    if rep.huge_files:
        L.append("")
        L.append("  ⚠ oversized files (>800 lines):")
        for h in rep.huge_files[:8]:
            L.append(f"    {h}")

    if rep.hype_flags:
        L.append("")
        L.append("  ⚠ naming-vs-content flags:")
        for h in rep.hype_flags:
            L.append(f"    {h}")

    if rep.secrets:
        L.append("")
        L.append("  ⛔ POSSIBLE SECRETS — review before publishing:")
        for s in rep.secrets[:12]:
            L.append(f"    {s['kind']}  →  {s['file']}")

    L.append(bar)
    verdict = "clean" if not (rep.secrets or rep.hype_flags) else "NEEDS REVIEW"
    L.append(f"  verdict: {verdict}")
    L.append(bar)
    return "\n".join(L)


def main() -> None:
    ap = argparse.ArgumentParser(description="honest codebase summarizer")
    ap.add_argument("path")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    root = Path(args.path).resolve()
    if not root.exists():
        sys.exit(f"no such path: {root}")
    rep = analyze(root)
    if args.json:
        print(json.dumps(asdict(rep), indent=2))
    else:
        print(render(rep))


if __name__ == "__main__":
    main()
