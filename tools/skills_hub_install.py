"""Skills Hub install/uninstall/update operations: quarantine staging, install-
target safety (symlink/junction, category-bucket and nested-skill checks),
lock-file-backed uninstall, bundle hashing and upstream update checks.

Split out of ``tools/skills_hub.py``; hub state (paths, ``HubLockFile``, audit log)
is still read from there at call time.
"""

from __future__ import annotations

import logging
import hashlib
import shutil
from contextlib import suppress
from datetime import UTC, datetime
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple
from agent.skill_utils import is_excluded_skill_path
from tools.skills_guard import ScanResult, content_hash
from tools.skills_hub_github import GitHubAuth
from tools.skills_hub_models import (
    SkillBundle, SkillSource, _normalize_lock_install_path, _validate_bundle_rel_path,
    _validate_install_parent_path, _validate_skill_name,
)

if TYPE_CHECKING:  # origin class; runtime use is via the lazy origin import
    from tools.skills_hub import HubLockFile

# Log-record parity with the origin module.
logger = logging.getLogger("tools.skills_hub")


def _is_path_redirect(path: Path) -> bool:
    """True when ``path`` is a symlink or (on Windows) a directory junction —
    either lets a writer in ``skills/`` redirect a later ``rmtree`` outside it.
    ``is_junction`` only exists on Python 3.12+ Windows; gate with ``hasattr``."""
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _resolve_lock_install_path(install_path: str, skill_name: str) -> Path:
    """Resolve a lock-file install path without allowing escapes from ``SKILLS_DIR``.

    Walks component-by-component refusing symlink/junction redirects (which
    ``Path.resolve`` would silently follow), then rejects both escape-out and
    ``resolved == SKILLS_DIR`` — an empty/``"."`` install_path resolves to the
    skills root and ``rmtree`` there would wipe every installed skill.
    """
    from tools.skills_hub import _skills_dir
    normalized = _normalize_lock_install_path(install_path, skill_name)
    target = skills_dir = _skills_dir()
    skills_root = skills_dir.resolve()
    for part in normalized.split("/"):
        target = target / part
        if _is_path_redirect(target):
            raise ValueError(f"Unsafe install path: {install_path}")
    target = target.resolve()
    if target == skills_root or not target.is_relative_to(skills_root):
        raise ValueError(f"Unsafe install path: {install_path}")
    return target


def quarantine_bundle(bundle: SkillBundle) -> Path:
    """Write a skill bundle to the quarantine directory for scanning."""
    from tools.skills_hub import _quarantine_dir, ensure_hub_dirs
    ensure_hub_dirs()
    skill_name = _validate_skill_name(bundle.name)
    # Validate every path before touching disk so a bad member aborts cleanly.
    validated_files = [(_validate_bundle_rel_path(rel_path), content) for rel_path, content in bundle.files.items()]
    quarantine_dir = _quarantine_dir()
    if _is_path_redirect(quarantine_dir):
        raise ValueError(f"Unsafe quarantine directory: {quarantine_dir}")
    # Per-request staging dir so concurrent installs/scans of one name never share a tree; the
    # bundle keeps its own name inside it because the scanner reports ``skill_path.name``.
    staging = Path(tempfile.mkdtemp(prefix=f"{skill_name}-", dir=quarantine_dir))
    dest = staging / skill_name
    try:
        dest.mkdir()
        for rel_path, file_content in validated_files:
            file_dest = dest.joinpath(*rel_path.split("/"))
            file_dest.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(file_content, bytes):
                file_dest.write_bytes(file_content)
            else:
                # newline="" keeps the bundle's LF bytes verbatim; the default None mode would
                # translate to os.linesep on Windows and desync content_hash from bundle_content_hash.
                file_dest.write_text(file_content, encoding="utf-8", newline="")
    except BaseException:
        # Callers only clean up a returned path: a failed or interrupted write must not strand a partial tree.
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return dest


def discard_quarantine(q_path: Path) -> None:
    """Remove a quarantined bundle together with its per-request staging dir."""
    from tools.skills_hub import _quarantine_dir
    root, staging = _quarantine_dir().resolve(), q_path.parent.resolve()
    shutil.rmtree(staging if staging != root and staging.is_relative_to(root) else q_path, ignore_errors=True)


_INSTALL_LOCK_HOLDER = threading.local()
# Same-profile installs queue: profile create spawns one install per hub skill at once, and two
# quick Desktop Install clicks must both land. One budget covers the whole wait, queued installs included.
_INSTALL_LOCK_TIMEOUT_S = 600.0


def hub_install_lock():
    """One profile's Skills Hub install lock (fetch through lock.json persistence), so a CLI and a
    dashboard install cannot interleave their target rmtree/move. Waits behind the running and queued
    installs; raises ``TimeoutError`` once this waiter has waited ``_INSTALL_LOCK_TIMEOUT_S`` in total."""
    from hermes_cli.auth import _file_lock
    from tools.skills_hub import _hub_dir, ensure_hub_dirs

    ensure_hub_dirs()
    return _file_lock(_hub_dir() / "install.lock", _INSTALL_LOCK_HOLDER, _INSTALL_LOCK_TIMEOUT_S,
                      f"Waited over {int(_INSTALL_LOCK_TIMEOUT_S // 60)} minutes for other Skills Hub installs in this "
                      f"profile (one may be waiting at its install prompt); try again once they finish")


def _category_skill_dirs(directory: Path) -> list[str]:
    """Names of non-hidden child dirs holding at least one active SKILL.md
    anywhere below (nested layouts like ``mlops/training/<skill>`` count).

    Vendored/cache/progressive-disclosure paths are pruned via
    :func:`is_excluded_skill_path` so a lone ``node_modules`` or
    ``references/pkg/SKILL.md`` does not make the directory a category.
    Shared with ``hermes_cli.skills_hub._existing_categories``.
    """
    return [
        entry.name for entry in directory.iterdir()
        if entry.is_dir() and not entry.name.startswith(".") and any(
            not is_excluded_skill_path(skill_md.relative_to(directory), root=directory)
            for skill_md in entry.rglob("SKILL.md")
        )
    ]


def _check_install_target(install_dir: Path) -> None:
    """Raise ValueError when installing at ``install_dir`` would destroy other skills.

    - Nesting inside an existing skill dir (``--category <existing-skill>``)
      would make a later update/uninstall of the outer skill rmtree the inner one.
    - A stray regular file at the target: rmtree would raise NotADirectoryError.
    - A category bucket (dir without SKILL.md that holds other skills) must never
      be silently wiped; a dir that directly contains SKILL.md is an existing
      install and stays overwritable (hub installs are lock-guarded in do_install).
    """
    from tools.skills_hub import _skills_dir
    # Refuse to nest a skill inside an existing skill directory. Installing with ``--category
    # <name-of-an-existing-skill>`` would create a hybrid skill-plus-category directory; a later update or
    # uninstall of the outer skill would then rmtree the inner one — the sibling case of the category-bucket
    # wipe reported in issue #75983.
    skills_root = _skills_dir().resolve()
    ancestor = install_dir.parent
    while ancestor != skills_root and ancestor.is_relative_to(skills_root):
        if (ancestor / "SKILL.md").is_file():
            raise ValueError(f"Refusing to install into '{ancestor.name}': it is an "
                             f"existing skill directory, not a category. Choose a different category.")
        ancestor = ancestor.parent
    if not install_dir.exists():
        return
    if not install_dir.is_dir():
        raise ValueError(f"Refusing to install: '{install_dir.name}' already exists "
                         f"and is not a directory. Remove it or choose a different skill name.")
    # Guard against silent data loss when the install target collides with an existing category bucket (a
    # directory that holds other skills). This was reported as GitHub issue #75983: installing a skill with
    # --name matching an existing category directory caused rmtree to wipe all sibling skills. A directory
    # that directly contains SKILL.md is an existing skill installation and stays overwritable
    # (hub-installed skills are additionally guarded by the lock-file check in do_install()). But a
    # directory that contains *other* skill directories is a category bucket and must NOT be silently
    # deleted.
    if not (install_dir / "SKILL.md").exists():
        skill_dirs_in = _category_skill_dirs(install_dir)
        if skill_dirs_in:
            raise ValueError(f"Refusing to overwrite category directory '{install_dir}' "
                             f"which contains {len(skill_dirs_in)} skill(s): {', '.join(sorted(skill_dirs_in))}. "
                             f"Use a different --name or install into a subcategory.")


class AdmissionRefused(ValueError):
    """A bundle the admission gate refused: refused for WHAT IT SAYS, not for a bad bundle."""


def _record_admission_fault(subject: str, detail: str, corpus: str = "") -> None:
    """Record a judge FAULT — an install that reached disk without being judged.

    Best-effort like the refusal row, but loud when it fails: a fault that cannot be written is
    exactly the silent failure the ledger exists to rule out.
    """
    try:
        from tools.skill_usage import record_admission_fault
        record_admission_fault(subject, detail=detail, corpus=corpus)
    except Exception:
        logger.warning("admission fault could not be recorded for %s: %s", subject, detail,
                       exc_info=True)


ROUTABILITY_KEY = "routability"


def measure_index_line(skill_md_path: Path) -> Optional[dict[str, Any]]:
    """Measure the prompt index line of ``skill_md_path`` with the harness's own renderers.

    One rule, one owner: the budget and the truncation come from ``agent.skill_utils``
    (``SKILL_PROMPT_DESC_LIMIT`` read at call time, ``extract_skill_description`` for the
    line the model actually sees), never from a local copy. The trigger SHAPE (X3) is NOT
    measured here — that verdict belongs to the ops sensor (``r1_index.py``).

    Returns ``{chars, limit, truncated, index_line, measured_at}``, or ``None`` when the
    SKILL.md cannot be read or parsed. A missing block means "not measured", never "passed";
    a failure here must never fail an install (caller logs at debug and stays silent).
    """
    try:
        from agent.skill_utils import (  # imported here so the budget is read at call time
            SKILL_PROMPT_DESC_LIMIT,
            _normalize_skill_description,
            extract_skill_description,
            is_skill_description_truncated_for_prompt,
            parse_frontmatter,
        )
        content = Path(skill_md_path).read_text(encoding="utf-8-sig")
        frontmatter, _body = parse_frontmatter(content)
        return {
            "chars": len(_normalize_skill_description(frontmatter)),
            "limit": SKILL_PROMPT_DESC_LIMIT,
            "truncated": bool(is_skill_description_truncated_for_prompt(frontmatter)),
            "index_line": extract_skill_description(frontmatter),
            "measured_at": datetime.now(UTC).isoformat(),
        }
    except Exception:
        logger.debug("Could not measure index line for %s", skill_md_path, exc_info=True)
        return None


def routability_warning(skill_name: str, block: Optional[dict[str, Any]]) -> Optional[str]:
    """The one CLI line for an over-budget index line; ``None`` when inside budget / unmeasured."""
    if not block or not block.get("truncated"):
        return None
    return (
        f"⚠ skill '{skill_name}': index line renders as \"{block.get('index_line', '')}\" "
        f"(cut at {block.get('limit')} of {block.get('chars')} chars) — the qualifier is lost; "
        f"ask the source to shorten the description or fix it upstream"
    )


def _check_admission(install_dir: Path, skill_name: str, quarantine_path: Path) -> None:
    """Raise ValueError when the bundle restates a skill the agent already has.

    The Hub is the second door a skill can arrive through, and it is the one that delivers a
    COPY: an install that restates a local skill leaves the agent with two skills answering
    one job, which is exactly the proliferation the pen gate stops. The judgement is the same
    one `skill_manage(action='create')` applies (`tools.skill_admission.py`, the port of the
    publish door's admission node), so a hub bundle cannot carry in what a hand-written draft
    would be refused for.

    A bundle that restates ITSELF (an update of an already-installed skill) is not a
    collision: the corpus excludes the target directory, and same-name docs are skipped.

    A fault in the judge fails OPEN here as it does at the pen — a hub install is the same
    policy question, and a broken judge must not wall off the door — but it is written to the
    admission ledger as a ``fault`` row, so an install that was never judged cannot be read as
    an install that was judged and passed.
    """
    try:
        from tools.skill_admission import refusal_message, verdict_for_content
        from agent.skill_utils import get_all_skills_dirs
    except Exception as e:
        logger.warning("admission judge unavailable for hub bundle %r; installing it", skill_name,
                       exc_info=True)
        _record_admission_fault(skill_name, "judge import fault, installed: %s: %s"
                                % (type(e).__name__, e))
        return
    skill_md = Path(quarantine_path) / "SKILL.md"
    try:
        content = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    roots = [Path(d) for d in get_all_skills_dirs()]
    try:
        verdict = verdict_for_content(skill_name, content, roots, exclude=[install_dir])
    except Exception as e:
        logger.warning("admission gate could not judge hub bundle %r; installing it", skill_name,
                       exc_info=True)
        _record_admission_fault(skill_name, "judge fault, installed: %s: %s"
                                % (type(e).__name__, e),
                                corpus=", ".join(str(r) for r in roots))
        return
    if verdict.get("disposition") not in ("fold", "reject"):
        return
    try:
        from tools.skill_usage import record_admission_refusal
        record_admission_refusal(skill_name, disposition=str(verdict.get("disposition") or ""),
                                 existing_skill=str(verdict.get("fold_target") or ""),
                                 reason=str(verdict.get("reason") or ""))
    except Exception:
        logger.debug("admission refusal ledger write failed for %s", skill_name, exc_info=True)
    hint = ""
    if verdict.get("fold_path"):
        hint = str(Path(str(verdict["fold_path"])).parent / "references" / f"{skill_name}.md")
    raise AdmissionRefused(refusal_message(verdict, references_hint=hint))


def install_from_quarantine(
    quarantine_path: Path, skill_name: str, category: str, bundle: SkillBundle, scan_result: ScanResult,
    scan_provenance: Optional[dict[str, Any]] = None,
    routability_notice: Optional[Callable[[str], None]] = None,
) -> Path:
    """Move a scanned skill from quarantine into the skills directory.

    Every hub install AND every hub update crosses here, so this is where a skill's prompt
    index line is measured (``measure_index_line``) before it enters the tree. The measurement
    is recorded on the lock entry and warned about at the CLI; it is NEVER a gate — routing
    quality is not a safety property and X3 stays the ops sensor's verdict.
    """
    from tools.skills_hub import HubLockFile, _quarantine_dir, _skills_dir, append_audit_log
    safe_skill_name = _validate_skill_name(skill_name)
    safe_category = _validate_install_parent_path(category) if category else ""
    quarantine_resolved = quarantine_path.resolve()
    if not quarantine_resolved.is_relative_to(_quarantine_dir().resolve()):
        raise ValueError(f"Unsafe quarantine path: {quarantine_path}")

    install_rel_path = f"{safe_category}/{safe_skill_name}" if safe_category else safe_skill_name
    # Same validator the uninstaller uses, so a lock entry can never point at a
    # symlink-redirected target.
    install_dir = _resolve_lock_install_path(install_rel_path, safe_skill_name)
    _check_install_target(install_dir)
    _check_admission(install_dir, safe_skill_name, quarantine_path)
    # Measured before any state changes: an absent block reads as "not measured", never "passed".
    routability = measure_index_line(quarantine_path / "SKILL.md")
    if install_dir.exists():
        shutil.rmtree(install_dir)

    try:
        skill_size = (quarantine_path / "SKILL.md").stat().st_size
    except OSError:
        skill_size = 0
    if skill_size > 100_000:
        logger.warning(
            "Skill '%s' has a large SKILL.md (%s chars). "
            "Large skills consume significant context when loaded. "
            "Consider asking the author to split it into smaller files.",
            safe_skill_name, f"{skill_size:,}",
        )

    # A symlink in the bundle would copy its target into skills/ and leak it
    # to the agent on the next skill_view.
    for entry in quarantine_path.rglob("*"):
        if _is_path_redirect(entry):
            try:
                rel = entry.relative_to(quarantine_resolved)
            except ValueError:
                rel = entry
            raise ValueError(f"Installed skill contains symlinks, which is not allowed: {rel}")

    install_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(quarantine_path), str(install_dir))
    if quarantine_path.parent.resolve() != _quarantine_dir().resolve():
        with suppress(OSError):
            quarantine_path.parent.rmdir()
    installed_hash = content_hash(install_dir)
    install_metadata = {**(bundle.metadata or {})}
    if routability is not None:
        install_metadata[ROUTABILITY_KEY] = routability
    HubLockFile().record_install(
        name=safe_skill_name, source=bundle.source, identifier=bundle.identifier, trust_level=bundle.trust_level,
        scan_verdict=scan_result.verdict, skill_hash=installed_hash,
        install_path=install_dir.resolve().relative_to(_skills_dir().resolve()).as_posix(),
        files=list(bundle.files.keys()), metadata=install_metadata,
        scan_provenance=scan_provenance or getattr(scan_result, "scan_provenance", None),
    )
    notice = routability_warning(safe_skill_name, routability)
    if notice:
        if routability_notice is not None:
            routability_notice(notice)
        else:
            logger.warning("%s", notice)
    append_audit_log("INSTALL", safe_skill_name, bundle.source, bundle.trust_level, scan_result.verdict,
                     installed_hash)
    try:
        from tools.skill_usage import record_installed
        record_installed(safe_skill_name)
    except Exception:
        logger.debug("Unable to record skill install lifecycle for %s", safe_skill_name, exc_info=True)
    return install_dir


def uninstall_skill(skill_name: str) -> tuple[bool, str]:
    """Remove a hub-installed skill. Refuses to remove builtins."""
    from tools.skills_hub import HubLockFile, append_audit_log
    lock = HubLockFile()
    entry = lock.get_installed(skill_name)
    if not entry:
        return False, f"'{skill_name}' is not a hub-installed skill (may be a builtin)"
    # The destructive boundary: whatever reaches rmtree MUST be inside
    # SKILLS_DIR and MUST NOT be SKILLS_DIR itself (see _resolve_lock_install_path).
    try:
        install_path = _resolve_lock_install_path(entry.get("install_path", ""), skill_name)
    except ValueError as exc:
        return False, f"Refusing to uninstall '{skill_name}': {exc}"
    if install_path.exists():
        shutil.rmtree(install_path)
    lock.record_uninstall(skill_name)
    append_audit_log("UNINSTALL", skill_name, entry["source"], entry["trust_level"], "n/a", "user_request")
    from hermes_cli.observability.shared_metrics_disabled import record_skill_removed
    record_skill_removed(skill_name)
    return True, f"Uninstalled '{skill_name}' from {entry['install_path']}"


def bundle_content_hash(bundle: SkillBundle) -> str:
    """Deterministic hash of an in-memory bundle.

    MUST stay symmetric with ``tools.skills_guard.content_hash`` (same skill
    from disk), which keys files by POSIX relative path. Windows bundle keys
    carry backslashes, which changed both bytes and sort order and made every
    skill report ``update_available`` forever — normalize before hashing. The
    path is hashed too so swapping contents between two files changes the hash.

    That function keys files by ``relative_to(...).as_posix()`` — forward slashes on every OS. See #62310.
    """
    h = hashlib.sha256()
    normalized = {rel_path.replace("\\", "/"): content for rel_path, content in bundle.files.items()}
    for rel_path in sorted(normalized):
        h.update(rel_path.encode("utf-8"))
        h.update(b"\x00")
        content = normalized[rel_path]
        h.update(content if isinstance(content, bytes) else content.encode("utf-8"))
    return f"sha256:{h.hexdigest()[:16]}"


_SOURCE_ID_ALIASES = {"skills.sh": "skills-sh"}


def _source_matches(source: SkillSource, source_name: str) -> bool:
    return source.source_id() == _SOURCE_ID_ALIASES.get(source_name, source_name)



def _current_revision_or_empty(src, identifier: str) -> str:
    """A probe failure must degrade one row to the full-fetch path, not abort the whole check."""
    try:
        return src.current_revision(identifier)
    except Exception:
        logger.debug("current_revision probe failed for %s", identifier, exc_info=True)
        return ""

def check_for_skill_updates(
    name: Optional[str] = None, *, lock: Optional[HubLockFile] = None,
    sources: Optional[list[SkillSource]] = None, auth: Optional[GitHubAuth] = None,
) -> list[dict]:
    """Check installed hub skills for upstream changes.

    Each entry is fetched ONLY from adapters matching its recorded source.
    Falling back to all sources let a same-named skill in a different registry
    satisfy the fetch and silently reassign provenance (names are not
    namespaced across registries), so a missing adapter reports "unavailable".
    """
    from tools.skills_hub import HubLockFile
    from tools.skills_hub_search import create_source_router
    lock = lock or HubLockFile()
    installed = lock.list_installed()
    if name:
        installed = [entry for entry in installed if entry.get("name") == name]
    if sources is None:
        sources = create_source_router(auth=auth)

    results: list[dict] = []
    for entry in installed:
        identifier, source_name = entry.get("identifier", ""), entry.get("source", "")
        row = {"name": entry.get("name", ""), "identifier": identifier, "source": source_name}
        try:
            install_dir = _resolve_lock_install_path(
                entry.get("install_path", ""), entry.get("name", "skill"))
            orphaned = not install_dir.is_dir()
        except (ValueError, OSError, RuntimeError):
            results.append({**row, "status": "invalid_install"})
            continue
        if orphaned:
            # The lock-file entry points at a directory that is gone: the fetched
            # bundle could never be applied, so skip the network cost entirely
            # instead of re-paying it on every update run (#104291).
            results.append({**row, "status": "orphaned"})
            continue
        matching = [src for src in sources if _source_matches(src, source_name)]
        recorded = (entry.get("metadata") or {}).get("source_revision", "")
        if recorded and any(_current_revision_or_empty(src, identifier) == recorded for src in matching):
            # Same upstream tree as at install time: the bundle bytes cannot differ, so
            # skip downloading SKILL.md + every support blob just to re-hash them (#101454).
            content_hash = entry.get("content_hash", "")
            results.append({**row, "status": "up_to_date", "current_hash": content_hash, "latest_hash": content_hash})
            continue
        bundle = None
        for src in matching:
            try:
                bundle = src.fetch(identifier)
            except Exception:
                bundle = None
            if bundle:
                break
        if not bundle:
            results.append({**row, "status": "unavailable"})
            continue
        current_hash, latest_hash = entry.get("content_hash", ""), bundle_content_hash(bundle)
        results.append({
            **row, "status": "up_to_date" if current_hash == latest_hash else "update_available",
            "current_hash": current_hash, "latest_hash": latest_hash, "bundle": bundle,
        })
    return results
