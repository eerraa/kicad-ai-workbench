"""Single-source entry skill and repository documentation contract checks (`skills/**` lint)."""
import re
import runpy
import unittest
from pathlib import Path
from urllib.parse import unquote

REPO = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO / "skills" / "kicad-verify-route"
SKILL_MD = SKILL_DIR / "SKILL.md"
REFS_DIR = SKILL_DIR / "references"

REQUIRED_REFERENCES = (
    "runs.md",
    "jobs.md",
    "release.md",
    "grid-routing.md",
    "pcb-edits.md",
    "schematic-review.md",
    "pcb-tools.md",
    "pcb-layout.md",
    "library.md",
    "source-apply.md",
    "profiles.md",
    "datasheets.md",
)

DEAD_PATTERNS = (
    r"\bkai integrate (?:install|uninstall) (?:codex|pi|claude|antigravity)\b",
    r"-(?:With(?:Aux)?Mcp|McpProfile|Register(?:Codex|Pi|Claude|Antigravity))\b",
    r"\.venv\\Scripts\\pdftotext\.exe",
    r"scripts\\pcb_native\\build\.py",
    r"pwsh -NoProfile -File \.\\kai\.ps1",
    r"\bkai integrate install skill path\b",
)

LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _strip_fenced_code(text: str) -> str:
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def _local_links(md_path: Path):
    body = _strip_fenced_code(md_path.read_text(encoding="utf-8"))
    for raw in LINK_RE.findall(body):
        target = raw.strip().partition(" ")[0]
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        path, _, anchor = target.partition("#")
        yield unquote(path), unquote(anchor)


def _headings(path: Path) -> set[str]:
    body = _strip_fenced_code(path.read_text(encoding="utf-8"))
    # Linked sections use plain ATX headings, including Korean text.
    return {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
            for title in re.findall(r"^#{1,6}\s+(.+)$", body, re.MULTILINE)}


def _parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        raise AssertionError("SKILL.md must start with YAML frontmatter '---'")
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end is None:
        raise AssertionError("SKILL.md frontmatter is missing closing '---'")
    raw_block = "\n".join(lines[1:end])
    try:
        import yaml

        class _NoDupLoader(yaml.SafeLoader):
            pass

        def _construct_mapping(loader, node, deep=False):
            seen = set()
            for key_node, _ in node.value:
                key = loader.construct_object(key_node, deep=deep)
                if key in seen:
                    raise AssertionError(f"duplicate YAML frontmatter key: {key!r}")
                seen.add(key)
            return loader.construct_mapping(node, deep=deep)

        _NoDupLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)
        parsed = yaml.load(raw_block, Loader=_NoDupLoader)
        if not isinstance(parsed, dict):
            raise AssertionError("SKILL.md frontmatter must parse as a YAML mapping")
        return {str(k): str(v) for k, v in parsed.items()}
    except ImportError:
        pass
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        if ":" not in line:
            raise AssertionError(f"unexpected frontmatter line: {line!r}")
        k, v = line.split(":", 1)
        key = k.strip()
        if key in fields:
            raise AssertionError(f"duplicate YAML frontmatter key: {key!r}")
        val = v.strip()
        if not (val.startswith(('"', "'")) and val.endswith(('"', "'"))):
            if ": " in val:
                raise AssertionError(f"unquoted ': ' in YAML scalar for {k!r}: {val!r}")
        fields[key] = val
    return fields


class SkillContractTest(unittest.TestCase):
    def test_entry_skill_frontmatter_size_and_structure(self):
        self.assertTrue(SKILL_MD.is_file(), f"missing SSOT entry skill: {SKILL_MD}")
        self.assertFalse((REPO / "templates" / "kicad-verify-route.SKILL.md").exists(),
                         "legacy templates/kicad-verify-route.SKILL.md must stay removed")
        self.assertFalse((SKILL_DIR / "scripts").exists(),
                         "skills/kicad-verify-route/ must not duplicate CLI commands under scripts/")

        text = SKILL_MD.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 100, f"SKILL.md should stay <=100 lines, got {len(lines)}")

        fm = _parse_frontmatter(text)
        self.assertEqual(fm.get("name"), "kicad-verify-route")
        self.assertTrue(fm.get("description"), "frontmatter description must be non-empty")
        self.assertNotIn("when_to_use", fm, "non-standard when_to_use must be merged into description")
        self.assertIn("Do not use", fm["description"], "description must include an explicit anti-trigger")

        self.assertTrue(REFS_DIR.is_dir())
        subdirs = [p.name for p in REFS_DIR.iterdir() if p.is_dir()]
        self.assertEqual(subdirs, [], f"references/ must stay 1-level deep, found subdirs: {subdirs}")
        present = {p.name for p in REFS_DIR.glob("*.md")}
        self.assertEqual(set(REQUIRED_REFERENCES), present,
                         f"references/ mismatch: missing={set(REQUIRED_REFERENCES) - present}, extra={present - set(REQUIRED_REFERENCES)}")

        linked = {target for target, _ in _local_links(SKILL_MD)}
        for ref in REQUIRED_REFERENCES:
            self.assertIn(f"references/{ref}", linked, f"SKILL.md must link to references/{ref}")

    def test_skill_markdown_files_are_path_neutral_and_self_contained(self):
        skill_root = SKILL_DIR.resolve()
        md_files = sorted(SKILL_DIR.rglob("*.md"))
        self.assertTrue(md_files)
        for md in md_files:
            rel = md.relative_to(REPO).as_posix()
            text = md.read_text(encoding="utf-8")
            with self.subTest(file=rel):
                self.assertIsNone(re.search(r"\{\{[A-Z_]+\}\}", text), f"unrendered placeholder in {rel}")
                self.assertNotIn("<WORKBENCH>", text, f"legacy <WORKBENCH> token in {rel}")
                self.assertIsNone(re.search(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]", text),
                                  f"Windows drive absolute path in {rel}")
                self.assertIsNone(re.search(r"\\\\[A-Za-z0-9_.-]+\\", text),
                                  f"UNC absolute path in {rel}")
                for target, _ in _local_links(md):
                    if not target:
                        continue
                    resolved = (md.parent / target).resolve()
                    self.assertTrue(resolved.is_relative_to(skill_root),
                                    f"link {target!r} in {rel} escapes skills/kicad-verify-route/")

    def test_agent_documents_are_english_only(self):
        for md in [REPO / "AGENTS.md", REPO / "docs/workbench-development.md",
                   REPO / "profiles/default.md", REPO / "profiles/keyboard.md", *SKILL_DIR.rglob("*.md")]:
            with self.subTest(file=md.name):
                self.assertNotRegex(md.read_text(encoding="utf-8"), r"[가-힣]")
                self.assertFalse(md.with_suffix(".ko.md").exists())

    def test_human_docs_link_both_languages(self):
        def destinations(path):
            return {re.sub(r"\.ko\.md$", ".md", link) for link, _ in _local_links(path)}

        for md in self.human_docs():
            ko = md.with_suffix(".ko.md")
            with self.subTest(file=md.relative_to(REPO)):
                self.assertIn((ko.name, ""), list(_local_links(md)))
                self.assertIn((md.name, ""), list(_local_links(ko)))
                self.assertEqual(destinations(md), destinations(ko))

    @staticmethod
    def human_docs():
        return [REPO / name for name in (
            "README.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md", "THIRD_PARTY_NOTICES.md",
            "bin/README.md", "profiles/README.md", "datasheets/README.md", "examples/two-resistor/README.md",
            "docs/cli-first-workbench.md", "docs/decisions.md")]

    def test_repo_and_portable_docs_have_valid_links_and_no_dead_commands(self):
        public_member = runpy.run_path(str(REPO / "package_release.py"))["public_member"]
        docs = {REPO / "AGENTS.md", *REPO.glob("docs/**/*.md"),
                *REPO.glob("profiles/*.md"), *SKILL_DIR.rglob("*.md")}
        for english in self.human_docs():
            docs.update((english, english.with_suffix(".ko.md")))
        links = {md: set() for md in docs}
        for md in sorted(docs):
            rel = md.relative_to(REPO).as_posix()
            text = md.read_text(encoding="utf-8")
            with self.subTest(file=rel):
                self.assertTrue(public_member(rel), f"missing from portable release: {rel}")
                for pat in DEAD_PATTERNS:
                    self.assertIsNone(re.search(pat, text), f"dead command pattern {pat!r} in {rel}")
            for target, anchor in _local_links(md):
                with self.subTest(file=rel, target=target, anchor=anchor):
                    resolved = (md.parent / target).resolve() if target else md
                    self.assertTrue(resolved.is_relative_to(REPO),
                                    f"link {target!r} in {rel} escapes repository")
                    self.assertTrue(resolved.exists(), f"missing in checkout: {resolved}")
                    name = resolved.relative_to(REPO).as_posix()
                    self.assertTrue(public_member(name), f"missing from portable release: {name}")
                    if resolved in docs:
                        links[md].add(resolved)
                    if anchor:
                        self.assertIn(anchor, _headings(resolved))

        pending = [REPO / "README.md", REPO / "AGENTS.md"]
        while pending:
            current = pending.pop()
            pending.extend(links.pop(current, ()))
        self.assertFalse(links, f"unreachable from README or AGENTS: {list(links)}")

    def test_windows_job_example_uses_the_shipped_launcher(self):
        for name in ("cli-first-workbench.md", "cli-first-workbench.ko.md"):
            with self.subTest(file=name):
                guide = (REPO / "docs" / name).read_text(encoding="utf-8")
                self.assertNotIn(r".\bin\kai.exe", guide)
                self.assertIn(r".\kai.ps1", guide)
                for command in ("validate", "submit"):
                    self.assertRegex(guide, rf"job {command} --request \$\w+")


if __name__ == "__main__":
    unittest.main()
