"""The spine's admission verbs, bound to whatever store handle the gateway carries (t-d588f37340).

The single spine takes a ``StoreHolder`` for every admission/runtime verb and returns dict rows
(``persistence.sqlite.authority._admission_store``). The public handle the gateway holds exposes the
admission REPOSITORY instead (``persistence_assembly.Persistence.admissions``), whose records are
``AdmissionRecord`` dataclasses. The gateway's admission code is written against dict rows and a
``db``, so this module is the ONE place the two meet: it resolves the handle's repository and
normalises records back to the dict shape the callers already read.

Nothing here decides storage behaviour: the spine owns every verb and every rule. This is a seam
adapter, deliberately thin and deliberately the only one.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any


def _handle(db: Any) -> Any:
    """The store handle behind *db*: a ``Persistence`` handle, or the deprecated ``SessionDB``
    façade that wraps one."""
    return getattr(db, "_store", db)


def _repo(db: Any, name: str) -> Any:
    repo = getattr(_handle(db), name, None)
    if repo is None:
        raise TypeError(f"{type(db).__name__} carries no {name!r} repository")
    return repo


def _mapping(value: Any) -> Any:
    """*value* as the dict rows the gateway reads, leaving ``None``/``False`` untouched."""
    if isinstance(value, (list, tuple)):
        return [_mapping(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return value


class _Admissions:
    """The admission ledger of the profile *db* is bound to, in the gateway's dict vocabulary."""

    def __init__(self, db: Any) -> None:
        self._repo = _repo(db, "admissions")

    def admit(self, **kwargs: Any):
        row, created = self._repo.admit(**kwargs)
        return _mapping(row), created

    def claim(self, **kwargs: Any):
        claimed = self._repo.claim(**kwargs)
        if claimed is False or claimed is None:
            return claimed
        return _mapping(claimed)

    def cancel(self, **kwargs: Any):
        return _mapping(self._repo.cancel(**kwargs))

    def list(self, **kwargs: Any):
        return _mapping(self._repo.list(**kwargs))

    def match(self, **kwargs: Any):
        return _mapping(self._repo.match(**kwargs))

    def find(self, **kwargs: Any):
        return _mapping(self._repo.find(**kwargs))

    def recover(self, **kwargs: Any):
        return self._repo.recover(**kwargs)

    def resolve_unknown(self, **kwargs: Any):
        return _mapping(self._repo.resolve_unknown(**kwargs))

    def rehome_queued(self, **kwargs: Any):
        return self._repo.rehome_queued(**kwargs)

    def settle(self, **kwargs: Any):
        return _mapping(self._repo.settle(**kwargs))

    def return_claim(self, **kwargs: Any):
        return _mapping(self._repo.return_claim(**kwargs))


class _Runtime:
    """The runtime ledger's epoch verbs, bound the same way."""

    def __init__(self, db: Any) -> None:
        self._repo = _repo(db, "runtime")

    def begin_epoch(self, **kwargs: Any) -> int:
        return self._repo.begin_epoch(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._repo, name)


def admissions(db: Any) -> _Admissions:
    """The admission ledger for *db* (see the module docstring for why this exists)."""
    return _Admissions(db)


def runtime(db: Any) -> _Runtime:
    """The runtime ledger for *db*."""
    return _Runtime(db)


# ── worker executions ────────────────────────────────────────────────────────────────────────────
# The gateway passes these as db-first callables into its durable-write wrapper, so they keep that
# shape here rather than becoming methods.

def _workers(db: Any) -> Any:
    return _repo(db, "worker_executions")


def register_worker_execution(db: Any, **kwargs: Any):
    return _mapping(_workers(db).register(**kwargs))


def adopt_worker_execution(db: Any, **kwargs: Any):
    return _mapping(_workers(db).adopt(**kwargs))


def mutate_worker_execution(db: Any, **kwargs: Any):
    return _mapping(_workers(db).persist_operation(**kwargs))
