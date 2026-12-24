"""The agent guide against the code it describes.

No input to the server exercises this: nothing imports AGENTS.md or the files
under docs/agents/, so a stale line in them fails nothing else.
"""

import re
from pathlib import Path

import withings_mcp

_REPO = Path(__file__).resolve().parents[1]
_AGENTS = _REPO / "AGENTS.md"
_PAGES = sorted((_REPO / "docs" / "agents").rglob("[!.]*.md"))

#: The target of an inline link to a markdown file: with or without `./`,
#: angle brackets, an anchor or a title.
_MD_LINK = re.compile(r"\]\(<?([^)>\s#]+\.md)(?=[#)>\s])")


def _table() -> list[tuple[str, set[Path]]]:
    """The first cell of each row of the table in AGENTS.md, and the pages it links to."""
    lines = _AGENTS.read_text(encoding="utf-8").splitlines()
    cells = [line.split("|")[1:3] for line in lines if line.startswith("| ")]
    return [
        (first, {_REPO / target for target in _MD_LINK.findall(read)})
        for first, read in cells
        if "`" in first
    ]


def test_every_test_the_agent_guide_names_exists():
    """The guide pins its invariants by naming the test, or test file, that holds each one."""
    guide = "".join(p.read_text(encoding="utf-8") for p in [_AGENTS, *_PAGES])
    cited = set(re.findall(r"\b(?:test_|Test[A-Z])\w+", guide))
    assert cited, "no test names found in the agent guide - the pattern has stopped matching"

    defined = set()
    for source in Path(__file__).parent.rglob("test_*.py"):
        text = source.read_text(encoding="utf-8")
        defined |= {source.stem, *re.findall(r"^ *(?:async )?(?:def|class) (\w+)", text, re.M)}
    missing = sorted(cited - defined)
    assert not missing, f"the agent guide names tests that do not exist: {missing}"


def test_every_link_in_the_agent_guide_resolves():
    broken = [
        f"{page.relative_to(_REPO).as_posix()} -> {target}"
        for page in [_AGENTS, *_PAGES]
        for target in _MD_LINK.findall(page.read_text(encoding="utf-8"))
        if "://" not in target and not (page.parent / target).is_file()
    ]
    assert not broken, f"links to files that do not exist: {broken}"


def test_the_agent_guide_table_names_every_module_and_page():
    """The table is what an agent is told to follow, so a link elsewhere is not enough.

    Each module is named rather than matched by a pattern, so a new one fails
    here until someone decides what to read before changing it.
    """
    table = _table()
    empty = [first for first, pages in table if not pages]
    assert not empty, f"rows of the AGENTS.md table that send to no guide page: {empty}"
    assert set().union(*(pages for _, pages in table)) == set(_PAGES)

    package = Path(withings_mcp.__file__).parent
    modules = {
        p.relative_to(package).as_posix()
        for p in package.rglob("[!.]*.py")
        if p.name != "__init__.py" or p.read_text(encoding="utf-8").strip()
    }
    named = {name for first, _ in table for name in re.findall(r"`([^`]+\.py)`", first)}
    assert named == modules
