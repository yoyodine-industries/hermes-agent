"""The install seam measures a skill's prompt index line (card t_6c6ecf16).

Every hub install AND every hub update crosses ``install_from_quarantine``. Routing quality is
measured there, recorded on the lock entry and warned about once — but never gated: the scan
verdict stays the safety boundary and X3 stays the ops sensor's (no second trigger regex here).
"""

import io

import agent.skill_utils as skill_utils
import pytest

import tools.skills_hub as hub
from tools.skills_hub_install import install_from_quarantine, quarantine_bundle, routability_warning
from tools.skills_hub_models import SkillBundle

LONG = ("Create new skills, modify and improve existing skills, and measure the trigger accuracy "
        "of a skill's description before shipping it to the corpus.")
SHORT = "Use when creating a skill or fixing its trigger accuracy."


@pytest.fixture
def hub_dirs(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    hub_dir = skills_dir / ".hub"
    for name, value in {
        "SKILLS_DIR": skills_dir, "HUB_DIR": hub_dir, "LOCK_FILE": hub_dir / "lock.json",
        "QUARANTINE_DIR": hub_dir / "quarantine", "AUDIT_LOG": hub_dir / "audit.log",
        "TAPS_FILE": hub_dir / "taps.json", "INDEX_CACHE_DIR": hub_dir / "index-cache",
    }.items():
        monkeypatch.setattr(hub, name, value, raising=False)
    return skills_dir, hub_dir


def _bundle(description: str, metadata: dict | None = None) -> SkillBundle:
    body = (
        "---\n"
        "name: demo\n"
        f'description: "{description}"\n'
        "---\n\n"
        "# Demo\n"
    )
    return SkillBundle(name="demo", files={"SKILL.md": body}, source="official",
                       identifier="official/demo", trust_level="builtin",
                       metadata=dict(metadata or {}))


def _install(description: str, metadata: dict | None = None, **kwargs):
    q_path = quarantine_bundle(_bundle(description, metadata))
    result = type("Scan", (), {"verdict": "safe", "scan_provenance": None})()
    return install_from_quarantine(q_path, "demo", "", _bundle(description, metadata), result, **kwargs)


def _record(hub_dir):
    return hub.HubLockFile(hub_dir / "lock.json").get_installed("demo")


def test_over_budget_description_warns_and_records_the_rendered_line(hub_dirs):
    _skills_dir, hub_dir = hub_dirs
    notices: list[str] = []

    _install(LONG, routability_notice=notices.append)

    block = _record(hub_dir)["metadata"]["routability"]
    assert block["truncated"] is True
    assert block["chars"] == len(LONG)
    assert block["limit"] == skill_utils.SKILL_PROMPT_DESC_LIMIT
    # The recorded line is exactly what the harness would serve, not a reconstruction.
    assert block["index_line"] == skill_utils.extract_skill_description({"description": LONG})
    assert block["index_line"].endswith("...")
    assert block["measured_at"]

    assert len(notices) == 1
    assert notices[0].startswith("⚠ skill 'demo': index line renders as ")
    assert f'"{block["index_line"]}"' in notices[0]
    assert f"(cut at {block['limit']} of {len(LONG)} chars)" in notices[0]


def test_inside_budget_description_records_untruncated_and_prints_nothing(hub_dirs):
    _skills_dir, hub_dir = hub_dirs
    notices: list[str] = []

    _install(SHORT, routability_notice=notices.append)

    block = _record(hub_dir)["metadata"]["routability"]
    assert block["truncated"] is False
    assert block["chars"] == len(SHORT)
    assert block["index_line"] == SHORT
    assert notices == []


def test_budget_is_read_from_the_harness_at_call_time(hub_dirs, monkeypatch):
    """Anti-literal guard: a module holding its own 60 fails this test."""
    _skills_dir, hub_dir = hub_dirs
    monkeypatch.setattr(skill_utils, "SKILL_PROMPT_DESC_LIMIT", 20)
    notices: list[str] = []

    _install(SHORT, routability_notice=notices.append)

    block = _record(hub_dir)["metadata"]["routability"]
    assert block["limit"] == 20
    assert block["truncated"] is True
    assert len(block["index_line"]) <= 20
    assert f"(cut at 20 of {len(SHORT)} chars)" in notices[0]


def test_measurement_failure_never_fails_the_install_and_stays_silent(hub_dirs, monkeypatch):
    _skills_dir, hub_dir = hub_dirs
    notices: list[str] = []

    def boom(_content):
        raise RuntimeError("frontmatter parser exploded")

    monkeypatch.setattr(skill_utils, "parse_frontmatter", boom)

    install_dir = _install(LONG, routability_notice=notices.append)

    assert (install_dir / "SKILL.md").exists()
    entry = _record(hub_dir)
    assert "routability" not in entry["metadata"]
    assert notices == []


def test_existing_bundle_metadata_is_preserved_next_to_the_measurement(hub_dirs):
    _skills_dir, hub_dir = hub_dirs

    _install(SHORT, metadata={"upstream_repo": "NousResearch/hermes-agent"}, routability_notice=lambda _m: None)

    metadata = _record(hub_dir)["metadata"]
    assert metadata["upstream_repo"] == "NousResearch/hermes-agent"
    assert metadata["routability"]["truncated"] is False


def test_update_of_an_installed_skill_crosses_the_same_seam(hub_dirs):
    """An update re-enters install_from_quarantine: the record moves with the new description."""
    _skills_dir, hub_dir = hub_dirs
    _install(SHORT, routability_notice=lambda _m: None)
    assert _record(hub_dir)["metadata"]["routability"]["truncated"] is False

    notices: list[str] = []
    _install(LONG, routability_notice=notices.append)

    block = _record(hub_dir)["metadata"]["routability"]
    assert block["truncated"] is True
    assert len(notices) == 1


MARKUP_DESCRIPTIONS = [
    # A closing tag: rich would raise MarkupError out of the CLI after a successful install.
    "Use when [/bold] a skill corpus is behind the deployed revision and the ops dashboard shows drift.",
    # A bracketed word: rich would silently eat it out of the line the warning exists to quote.
    "Use when a [tool] is set and the skill corpus is behind the deployed revision on this host by commits.",
]


@pytest.mark.parametrize("description", MARKUP_DESCRIPTIONS,
                         ids=["closing-tag", "bracketed-word"])
def test_cli_notice_prints_third_party_markup_verbatim(hub_dirs, description):
    """The CLI notice prints the skill's own text as plain text: no crash, no markup eaten."""
    from rich.console import Console

    from hermes_cli.skills_hub import _routability_notice_printer

    _skills_dir, hub_dir = hub_dirs
    buf = io.StringIO()
    console = Console(file=buf, width=2000, no_color=True, force_terminal=False)

    # The old call site was ``lambda msg: c.print(f"[yellow]{msg}[/]")``: this raises
    # MarkupError for the closing-tag case once the install has already landed.
    install_dir = _install(description, routability_notice=_routability_notice_printer(console))

    assert (install_dir / "SKILL.md").exists()
    block = _record(hub_dir)["metadata"]["routability"]
    assert block["truncated"] is True
    out = buf.getvalue()
    # Verbatim: the exact notice line, third-party markup intact as characters.
    assert routability_warning("demo", block) in out
    for token in ("[/bold]", "[tool]"):
        if token in description:
            assert token in block["index_line"]
            assert token in out
