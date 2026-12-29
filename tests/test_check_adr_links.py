"""scripts/check-adr-links.py — dead paths and links in accepted, non-superseded ADRs."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers import load_script

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check-adr-links.py"


@pytest.fixture(scope="module")
def mod():
    return load_script(SCRIPT.name, "check_adr_links")


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "docs" / "adr").mkdir(parents=True)
    return root


def _adr(root: Path, name: str, text: str) -> Path:
    path = root / "docs" / "adr" / name
    path.write_text(text, encoding="utf-8")
    return path


def test_repository_has_no_new_dead_references(mod):
    assert mod.new_dead_references(ROOT) == []
    assert mod.load_baseline(mod.DEFAULT_BASELINE) <= {reference.key() for reference in mod.dead_references(ROOT)}


@pytest.mark.parametrize(
    ("line", "status", "enforced"),
    [
        ("**Status:** Accepted (2026-12-12); amended", "Accepted (2026-12-12); amended", True),
        ("- Status: accepted; references fixed", "accepted; references fixed", True),
        ("Status: Accepted", "Accepted", True),
        ("Status: Accepted; superseded by ADR 0002", "Accepted; superseded by ADR 0002", False),
        ("**Status:** Accepted; superseded in part by ADR 0002", "Accepted; superseded in part by ADR 0002", True),
        ("**Status:** Proposed (2026-12-12)", "Proposed (2026-12-12)", False),
        ("**Status:** Retired (2026-12-10)", "Retired (2026-12-10)", False),
        ("**Status:** Under revision", "Under revision", False),
        ("**Status:** Rejected", "Rejected", False),
    ],
)
def test_status_parsing_and_enforcement(mod, line, status, enforced):
    text = f"# ADR 0001: x\n\n{line}\n"
    assert mod.adr_status(text) == status
    assert mod.is_enforced(text) is enforced


def test_wrapped_status_is_joined_and_checked(mod):
    wrapped = "# ADR 0001: x\n**Status:** Accepted (2026-12-12);\nsuperseded by ADR 0002\n**Decided by:** someone\n"
    assert mod.adr_status(wrapped) == "Accepted (2026-12-12); superseded by ADR 0002"
    assert mod.is_enforced(wrapped) is False

    partial = wrapped.replace("superseded by ADR 0002", "superseded in part by ADR 0002")
    assert mod.is_enforced(partial) is True


def test_status_stops_at_blank_line(mod):
    text = "# ADR 0001: x\n**Status:** Accepted\n\nBody mentions superseded by ADR 0002.\n"
    assert mod.adr_status(text) == "Accepted"
    assert mod.is_enforced(text) is True


def test_missing_status_is_not_enforced(mod):
    assert mod.adr_status("# ADR 0001: x\n\nNo status here.\n") is None
    assert mod.is_enforced("# ADR 0001: x\n\nNo status here.\n") is False


def test_dead_paths_and_links_in_accepted_adrs(mod, tmp_path):
    root = _repo(tmp_path)
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "mod.py").write_text("")
    (root / "docs" / "guide.md").write_text("")
    (root / "scripts").mkdir()
    (root / "scripts" / "tool.py").write_text("")
    _adr(
        root,
        "0001-good.md",
        "# ADR 0001: good\nStatus: Accepted\n\n"
        "`src/pkg/mod.py`, `scripts/tool.py --flag`, `not/a/path`, `   `\n"
        "`[code](ignored.md)`\n"
        "[guide](../guide.md#section) [root](/docs/guide.md) [web](https://example.com)\n"
        "[mail](mailto:a@b.c) [anchor](#part) ![image](missing.png)\n",
    )
    _adr(
        root,
        "0002-bad.md",
        "# ADR 0002: bad\n**Status:** Accepted\n\nDead `src/gone.py`, `docs/gone.md`, and [link](../gone.md#x).\n",
    )
    assert mod.dead_references(root) == [
        mod.DeadReference("docs/adr/0002-bad.md", 4, "path", "src/gone.py"),
        mod.DeadReference("docs/adr/0002-bad.md", 4, "path", "docs/gone.md"),
        mod.DeadReference("docs/adr/0002-bad.md", 4, "link", "../gone.md"),
    ]


def test_wrapped_code_spans_and_links_are_scanned_as_blocks(mod, tmp_path):
    root = _repo(tmp_path)
    _adr(
        root,
        "0001-wrapped.md",
        "# ADR 0001\nStatus: Accepted\n\n"
        "A wrapped span `starts here\n"
        "and ends here` then `src/gone.py`.\n"
        "\n"
        "A [wrapped\n"
        "link](../gone.md).\n",
    )
    assert mod.dead_references(root) == [
        mod.DeadReference("docs/adr/0001-wrapped.md", 5, "path", "src/gone.py"),
        mod.DeadReference("docs/adr/0001-wrapped.md", 7, "link", "../gone.md"),
    ]


def test_placeholders_and_globs_are_not_dead(mod, tmp_path):
    root = _repo(tmp_path)
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "pr_review_one.py").write_text("")
    _adr(
        root,
        "0001-patterns.md",
        "# ADR 0001\nStatus: Accepted\n\n"
        "`scripts/…`, `scripts/...`, `docs/adr/NNN-…md`, `src/pkg/<name>.py`,\n"
        "`src/pkg/pr_review*.py`, and `src/pkg/missing*.py`.\n",
    )
    assert [reference.target for reference in mod.dead_references(root)] == ["src/pkg/missing*.py"]


def test_only_accepted_non_superseded_adrs_are_checked(mod, tmp_path):
    root = _repo(tmp_path)
    _adr(
        root,
        "0001-proposed.md",
        "# ADR 0001\n**Status:** Proposed\n`src/missing.py` [x](../missing.md)\n",
    )
    _adr(
        root,
        "0002-retired.md",
        "# ADR 0002\n**Status:** Retired\n`src/missing.py`\n",
    )
    _adr(
        root,
        "0003-superseded.md",
        "# ADR 0003\n**Status:** Accepted; superseded by ADR 0004\n`src/missing.py`\n",
    )
    _adr(root, "README.md", "[x](../missing.md)\n")
    assert mod.dead_references(root) == []


def test_fenced_code_is_ignored_and_closing_fence_resumes_checks(mod, tmp_path):
    root = _repo(tmp_path)
    _adr(
        root,
        "0001-fenced.md",
        "# ADR 0001\nStatus: Accepted\n"
        "```markdown\n`src/inside.py` [x](../inside.md)\n```\n"
        "~~~\n`docs/also-inside.md`\n~~~\n"
        "After: `src/outside.py`\n",
    )
    assert [ref.target for ref in mod.dead_references(root)] == ["src/outside.py"]


def test_unclosed_fence_hides_the_rest(mod, tmp_path):
    root = _repo(tmp_path)
    _adr(root, "0001-open.md", "# ADR 0001\nStatus: Accepted\n```\n`src/missing.py`\n")
    assert mod.dead_references(root) == []


def test_reference_style_link_definition_is_checked(mod, tmp_path):
    root = _repo(tmp_path)
    _adr(
        root,
        "0001-ref.md",
        '# ADR 0001\nStatus: Accepted\n\n[text][ref]\n\n[ref]: <../missing file.md> "Title"\n',
    )
    assert [ref.target for ref in mod.dead_references(root)] == ["../missing file.md"]


def test_link_target_normalization(mod):
    assert mod._link_destination("<../missing.md>") == "../missing.md"
    assert mod._link_destination("<../missing.md") == "../missing.md"
    assert mod._link_destination('../missing.md "Title"') == "../missing.md"
    assert mod._link_destination("") == ""
    assert mod._local_target("https://example.com/x") is None
    assert mod._local_target("//cdn.example.com/x") is None
    assert mod._local_target("#anchor") is None
    assert mod._local_target("") is None
    assert mod._local_target("docs/a%20b.md?x=1#part") == "docs/a b.md"
    assert mod._local_target("../../../etc/passwd") == "../../../etc/passwd"


def test_links_must_stay_inside_the_repository(mod, tmp_path):
    root = _repo(tmp_path)
    (tmp_path / "outside.md").write_text("outside")
    _adr(root, "0001-escape.md", "# ADR 0001\nStatus: Accepted\n[out](../../../outside.md)\n")
    assert [ref.target for ref in mod.dead_references(root)] == ["../../../outside.md"]


def test_unresolvable_path_is_dead(mod, tmp_path, monkeypatch):
    root = _repo(tmp_path)
    original = Path.resolve

    def resolve(self, *args, **kwargs):
        if self.name == "boom":
            raise OSError("cannot resolve")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert mod._exists(root, root, "boom") is False
    assert mod._exists(root, root, "docs/adr") is True


def test_missing_adr_directory_has_no_references(mod, tmp_path):
    assert mod.dead_references(tmp_path / "empty") == []


def test_baseline_suppresses_known_references_only(mod, tmp_path):
    root = _repo(tmp_path)
    _adr(
        root,
        "0001-known.md",
        "# ADR 0001\nStatus: Accepted\n`src/old.py` [old](../old.md)\n",
    )
    _adr(root, "0002-new.md", "# ADR 0002\nStatus: Accepted\n`src/new.py`\n")
    baseline = tmp_path / "baseline.txt"
    assert mod.load_baseline(baseline) == set()
    baseline.write_text(
        "# known on main\n\ndocs/adr/0001-known.md: src/old.py\ndocs/adr/0001-known.md: ../old.md\n",
        encoding="utf-8",
    )
    assert mod.load_baseline(baseline) == {
        ("docs/adr/0001-known.md", "src/old.py"),
        ("docs/adr/0001-known.md", "../old.md"),
    }
    assert [ref.target for ref in mod.new_dead_references(root, baseline)] == ["src/new.py"]


def test_malformed_baseline_is_rejected(mod, tmp_path):
    root = _repo(tmp_path)
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("not a baseline entry\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected `<adr path>: <target>`"):
        mod.new_dead_references(root, baseline)
    with pytest.raises(ValueError, match="expected `<adr path>: <target>`"):
        mod.load_baseline(baseline)


def test_cli_reports_new_dead_references_and_respects_baseline(mod, tmp_path, capsys):
    root = _repo(tmp_path)
    _adr(root, "0001-bad.md", "# ADR 0001\nStatus: Accepted\n`src/missing.py`\n")
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("", encoding="utf-8")

    assert mod.main(["--root", str(root), "--baseline", str(baseline)]) == 1
    out = capsys.readouterr().out
    assert "docs/adr/0001-bad.md:3: path does not exist: src/missing.py" in out

    baseline.write_text("docs/adr/0001-bad.md: src/missing.py\n", encoding="utf-8")
    assert mod.main(["--root", str(root), "--baseline", str(baseline)]) == 0
    assert capsys.readouterr().out == ""

    baseline.write_text("# empty\n", encoding="utf-8")
    _adr(root, "0001-bad.md", "# ADR 0001\nStatus: Accepted\nAll good.\n")
    assert mod.main(["--root", str(root), "--baseline", str(baseline)]) == 0


def test_cli_baseline_error_exits_2(mod, tmp_path, capsys):
    root = _repo(tmp_path)
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("broken\n", encoding="utf-8")
    assert mod.main(["--root", str(root), "--baseline", str(baseline)]) == 2
    assert "error:" in capsys.readouterr().err
