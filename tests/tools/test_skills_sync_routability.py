"""The bundled seed seam records the same index-line measurement (card t_6c6ecf16, P2).

``_install_new_skill`` and the replace leg of ``_update_existing_skill`` copy the pack's bytes
into the tree, so they measure like the hub seam does. A skipped user-modified copy is NOT
measured — those are not the pack's bytes.
"""

import pytest

import tools.skills_hub as hub
import tools.skills_sync as sync
from tools.skills_sync import _SyncState, _install_new_skill, _update_existing_skill, dir_hash

LONG = ("Create new skills, modify and improve existing skills, and measure the trigger accuracy "
        "of a skill's description before shipping it to the corpus.")
SHORT = "Use when creating a skill or fixing its trigger accuracy."


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    hub_dir = skills_dir / ".hub"
    monkeypatch.setattr(hub, "SKILLS_DIR", skills_dir, raising=False)
    monkeypatch.setattr(hub, "HUB_DIR", hub_dir, raising=False)
    monkeypatch.setattr(hub, "LOCK_FILE", hub_dir / "lock.json", raising=False)
    monkeypatch.setattr(sync, "SKILLS_DIR", skills_dir, raising=False)
    monkeypatch.setattr(sync, "MANIFEST_FILE", skills_dir / ".bundled_manifest", raising=False)
    return skills_dir


def _skill_dir(tmp_path, description: str):
    src = tmp_path / "bundled" / "demo"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        f'---\nname: demo\ndescription: "{description}"\n---\n\n# Demo\n', encoding="utf-8")
    return src


def _recorded(skills_dir):
    return hub.HubLockFile(skills_dir / ".hub" / "lock.json").get_routability("demo")


def test_new_bundled_skill_is_measured_recorded_and_warned(seeded, tmp_path, capsys):
    src = _skill_dir(tmp_path, LONG)
    dest = seeded / "demo"
    st = _SyncState(manifest={}, quiet=False)

    _install_new_skill(st, "demo", src, dest, dir_hash(src))

    block = _recorded(seeded)
    assert block["truncated"] is True
    assert block["chars"] == len(LONG)
    out = capsys.readouterr().out
    assert "⚠ skill 'demo': index line renders as" in out
    assert f"(cut at {block['limit']} of {len(LONG)} chars)" in out
    assert st.copied == ["demo"]


def test_inside_budget_bundled_skill_records_untruncated_and_says_nothing(seeded, tmp_path, capsys):
    src = _skill_dir(tmp_path, SHORT)
    st = _SyncState(manifest={}, quiet=False)

    _install_new_skill(st, "demo", src, seeded / "demo", dir_hash(src))

    assert _recorded(seeded)["truncated"] is False
    assert "⚠" not in capsys.readouterr().out


def test_update_replace_leg_records_the_new_bytes(seeded, tmp_path, capsys):
    src = _skill_dir(tmp_path, LONG)
    dest = seeded / "demo"
    dest.mkdir(parents=True)
    (dest / "SKILL.md").write_text('---\nname: demo\ndescription: "old"\n---\n', encoding="utf-8")
    st = _SyncState(manifest={"demo": dir_hash(dest)}, quiet=False)

    _update_existing_skill(st, "demo", src, dest, dir_hash(src))

    assert st.updated == ["demo"]
    assert _recorded(seeded)["chars"] == len(LONG)
    assert "⚠ skill 'demo'" in capsys.readouterr().out


def test_skipped_user_modified_copy_is_not_measured(seeded, tmp_path, capsys):
    """A user's own edit is not the pack's bytes: no record, no warning."""
    src = _skill_dir(tmp_path, LONG)
    dest = seeded / "demo"
    dest.mkdir(parents=True)
    (dest / "SKILL.md").write_text('---\nname: demo\ndescription: "mine"\n---\nmy notes\n', encoding="utf-8")
    st = _SyncState(manifest={"demo": "origin-hash-that-does-not-match"}, quiet=False)

    _update_existing_skill(st, "demo", src, dest, dir_hash(src))

    assert st.user_modified == ["demo"]
    assert (dest / "SKILL.md").read_text(encoding="utf-8").endswith("my notes\n")
    assert _recorded(seeded) is None
    assert "⚠" not in capsys.readouterr().out
