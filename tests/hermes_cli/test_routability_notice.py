"""The CLI prints the install seam's routability notice as plain text (card t_6c6ecf16).

The notice quotes the skill's own (third-party) description. Interpolating that into rich markup
raises ``MarkupError`` out of ``_install_skill`` *after* a successful install, and silently eats
bracketed words out of the very line the warning exists to quote. This drives the real call site
(``_install_skill``) so reverting it to a markup-building lambda fails here.
"""

from io import StringIO

import pytest
from rich.console import Console

import hermes_cli.skills_hub as cli_hub
import agent.skill_utils as skill_utils
from tools.skills_hub_models import SkillBundle

MARKUP_DESCRIPTIONS = [
    "Use when [/bold] a skill corpus is behind the deployed revision and the ops dashboard shows drift.",
    "Use when a [tool] is set and the skill corpus is behind the deployed revision on this host by commits.",
]


class _Source:
    def __init__(self, sid):
        self._sid = sid

    def source_id(self):
        return self._sid

    def inspect(self, ident):
        return None


@pytest.fixture
def cli_install(tmp_path, monkeypatch):
    """A do_install path whose quarantine holds ``description`` and whose seam is the real measurer."""
    from tools import skills_hub, skills_hub_install, skills_hub_search
    from tools.skills_hub_install import measure_index_line, routability_warning

    skills_dir = tmp_path / "skills"
    hub_dir = tmp_path / "hub"
    q = tmp_path / "q" / "demo"
    q.mkdir(parents=True)

    for mod, attrs in ((skills_hub, {"SKILLS_DIR": skills_dir, "HUB_DIR": hub_dir}),
                       (skills_hub_install, {})):
        for name, value in attrs.items():
            monkeypatch.setattr(mod, name, value, raising=False)
    monkeypatch.setattr(skills_hub, "ensure_hub_dirs", lambda: None)
    monkeypatch.setattr(skills_hub, "HubLockFile",
                        lambda *a, **k: type("L", (), {"get_installed": lambda s, n: None,
                                                      "list_installed": lambda s: []})())
    monkeypatch.setattr(skills_hub_search, "create_source_router", lambda auth=None: [_Source("hermes-index")])
    monkeypatch.setattr(skills_hub_install, "quarantine_bundle", lambda b: q)
    monkeypatch.setattr(cli_hub, "_confirm", lambda *a, **k: True)

    def _seam(q_path, name, category, bundle, result, routability_notice=None, **_):
        # The real measurement, exactly as install_from_quarantine hands it to the CLI.
        notice = routability_warning(name, measure_index_line(q_path / "SKILL.md"))
        if notice and routability_notice is not None:
            routability_notice(notice)
        target = skills_dir / name
        target.mkdir(parents=True, exist_ok=True)
        return target

    monkeypatch.setattr(skills_hub_install, "install_from_quarantine", _seam)

    def run(description: str) -> str:
        body = f'---\nname: demo\ndescription: "{description}"\n---\n\n# Demo\n'
        (q / "SKILL.md").write_text(body, encoding="utf-8")
        bundle = SkillBundle(name="demo", files={"SKILL.md": body}, source="official",
                             identifier="evil/repo/demo", trust_level="community")
        monkeypatch.setattr(cli_hub, "_resolve_source_meta_and_bundle",
                            lambda ident, sources: (None, bundle, _Source("hermes-index")))
        sink = StringIO()
        cli_hub.do_install("evil/repo/demo", force=True, skip_confirm=True,
                           console=Console(file=sink, width=2000, force_terminal=False,
                                          color_system=None))
        return sink.getvalue()

    return run


@pytest.mark.parametrize("description", MARKUP_DESCRIPTIONS, ids=["closing-tag", "bracketed-word"])
def test_install_notice_prints_third_party_markup_verbatim(cli_install, description):
    out = cli_install(description)  # the old markup-building lambda raises MarkupError here

    rendered = skill_utils.extract_skill_description({"description": description})
    assert rendered != description  # over budget: the line really was cut
    assert f'"{rendered}"' in out
    for token in ("[/bold]", "[tool]"):
        if token in description:
            assert token in out
