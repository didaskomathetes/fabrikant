"""A third-party hosting provider written against the released API keeps working.

``OldProvider`` stands for a plugin that was written before ``PullRequest.from_fork`` and
``updated_at`` existed. Do **not** adapt it when the ports change: if it stops working, the core
broke third-party plugins.
"""

from __future__ import annotations

import importlib.metadata

import pytest

import fabrikant.scheduler
from fabrikant import retry_chains
from fabrikant.hosting import (
    BaseProvider,
    HostingNotSupported,
    Issue,
    Provider,
    PullRequest,
    RepoRef,
    get_provider,
    spec_context,
)
from fabrikant.hosting import registry as registry_mod
from fabrikant.steps.issue import _step_issue
from fabrikant.steps.pr import _step_pr

HOSTING = "oldhost"
SPEC = {"hosting": HOSTING}


class OldProvider(BaseProvider):
    """Core operations plus listing, using only what the released API offered."""

    name = HOSTING

    def __init__(self):
        self.head_sha = "abc123"
        self.created: list[str] = []

    def parse_repo(self, ref):
        owner, _, name = ref.partition("/")
        return RepoRef("old.example", owner, name)

    def create_issue(self, ref, title, body="", labels=None):
        self.created.append(title)
        return Issue(1, title, body, "open", labels or [], "https://old.example/o/r/issues/1")

    def get_issue(self, ref, number):
        return Issue(number, "t", "", "open", [], "")

    def edit_issue(self, ref, number, **kwargs):
        return self.get_issue(ref, number)

    def create_pr(self, ref, *, title, head, base, body=""):
        return self.get_pr(ref, 7)

    def get_pr(self, ref, number):
        return PullRequest(number, "t", "", "open", [], "u", "branch", self.head_sha, "main")

    def merge_pr(self, ref, number, *, method="squash", sha=None):
        return self.get_pr(ref, number)

    def list_prs(self, ref, **kwargs):
        return [self.get_pr(ref, 7)]


@pytest.fixture
def provider(monkeypatch):
    """``OldProvider`` registered with ``register_provider``; the registry is restored afterwards."""
    monkeypatch.setattr(registry_mod, "_REGISTRY", dict(registry_mod._REGISTRY))
    instance = OldProvider()
    registry_mod.register_provider(HOSTING, lambda repo, spec, role: instance)
    return instance


@pytest.fixture
def started(monkeypatch):
    """Triggers the scheduler would start a run for."""
    triggers: list[str] = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda p, loop, trigger, **kw: triggers.append(trigger))
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda p, loop: set(triggers))
    return triggers


def _poll(sched, **trigger):
    sched._check_pr("p", "l", SPEC, {"repo": "o/r", "poll": 0, "reconcile": True, **trigger})


def test_entry_point_registration(monkeypatch):
    monkeypatch.setattr(registry_mod, "_REGISTRY", dict(registry_mod._REGISTRY))
    instance = OldProvider()

    class EntryPoint:
        name = HOSTING

        def load(self):
            return lambda repo, spec, role: instance

    class EntryPoints:
        def select(self, group):
            return [EntryPoint()] if group == "fabrikant.hosting_provider" else []

    monkeypatch.setattr(importlib.metadata, "entry_points", EntryPoints)
    registry_mod.load_entry_points()
    assert get_provider("o/r", spec=SPEC) is instance


def test_step_runs_on_old_provider(provider):
    with spec_context(SPEC):
        result = _step_issue({}, {"action": "create", "repo": "o/r", "title": "hello"})
    assert result["ok"], result
    assert provider.created == ["hello"]


def test_on_pr_does_not_trust_unknown_origin_and_says_why(provider, started, logs):
    sched = fabrikant.scheduler.Scheduler()
    _poll(sched)
    _poll(sched)
    assert started == []
    [line] = [line for line in logs().splitlines() if "PullRequest.from_fork" in line]
    assert "OldProvider" in line and "forks: true" in line


@pytest.mark.parametrize("reconcile", [True, "head", "updated", False])
def test_on_pr_with_forks_accepted(provider, started, reconcile):
    sched = fabrikant.scheduler.Scheduler()
    _poll(sched, forks=True, reconcile=reconcile)
    _poll(sched, forks=True, reconcile=reconcile)
    first = list(started)
    assert len(first) == (1 if reconcile else 0)  # event mode only initializes
    provider.head_sha = "def456"
    _poll(sched, forks=True, reconcile=reconcile)
    # without `updated_at` a new head is still a change; `reconcile: true` stays once per PR
    assert len(started) - len(first) == (0 if reconcile is True else 1)


def test_missing_updated_at_is_reported_once(provider, started, logs):
    sched = fabrikant.scheduler.Scheduler()
    _poll(sched, forks=True, reconcile="updated")
    _poll(sched, forks=True, reconcile="updated")
    [line] = [line for line in logs().splitlines() if "PullRequest.updated_at" in line]
    assert "OldProvider" in line
    assert started == ["on_pr:#7@abc123"]


def test_retry_does_not_trust_unknown_origin_and_says_why(provider, logs):
    unknown = retry_chains._attempt_vars("pr:o/r#7", SPEC)
    assert (unknown.vars, unknown.dismissed) == (None, True)
    out = logs()
    assert "OldProvider" in out and "PullRequest.from_fork" in out


def test_retry_with_forks_accepted_keys_on_the_head(provider):
    result = retry_chains._attempt_vars("pr:o/r#7", SPEC, accept_forks=True)
    assert result.vars is not None and result.reason == "" and not result.dismissed
    assert retry_chains._trigger_for_key("pr:o/r#7", result.vars, per_update=True) == "on_pr:#7@abc123"


class DuckProvider:
    """The same released API without inheriting from anything (ADR 0062)."""

    name = HOSTING

    def __init__(self):
        self.labelled: list[tuple[int, list[str]]] = []

    def list_prs(self, ref, **kwargs):
        return [PullRequest(7, "t", "", "open", [], "u", "work", "abc123", "main")]

    def add_labels(self, ref, number, labels):
        self.labelled.append((number, labels))

    def issue_dependencies(self, ref, number, **kwargs):
        return [Issue(2, "blocker", "", "open", [], "")]


def test_duck_typed_adapter_is_wrapped_and_deprecated(monkeypatch, caplog):
    monkeypatch.setattr(registry_mod, "_REGISTRY", dict(registry_mod._REGISTRY))
    duck = DuckProvider()
    registry_mod.register_provider(HOSTING, lambda repo, spec, role: duck)  # pyright: ignore[reportArgumentType]
    with spec_context(SPEC), caplog.at_level("WARNING"):
        provider = get_provider("o/r")
        result = _step_pr({}, {"repo": "o/r", "head": "work", "base": "main", "labels": ["bot"]})
    assert result["ok"], result
    assert duck.labelled == [(7, ["bot"])]
    blocked = fabrikant.scheduler._unresolved_blockers("o/r", provider, Issue(1, "t", "", "open", [], ""))
    assert blocked == ["#2"]

    assert isinstance(provider, Provider) and provider.adapter_name == "DuckProvider"
    assert provider.has_credentials()  # the port's default
    assert getattr(provider, "labelled") is duck.labelled  # noqa: B009 - beyond the port: the adapter's own
    with pytest.raises(HostingNotSupported, match="oldhost: get_pr"):
        provider.get_pr("o/r", 7)
    assert caplog.text.count("DuckProvider does not subclass") == 1


class LegacyIssueProvider(DuckProvider):
    """Released API: ``create_issue`` without the new ``milestone`` parameter."""

    def __init__(self):
        super().__init__()
        self.created: list[tuple[str, str, str, list[str] | None]] = []

    def create_issue(self, ref, title, body="", labels=None):
        self.created.append((ref, title, body, labels))
        return Issue(1, title, body, "open", labels or [], "https://old.example/o/r/issues/1")


def test_legacy_create_issue_milestone_is_a_declared_gap():
    from fabrikant.hosting.compat import as_provider

    adapter = LegacyIssueProvider()
    provider = as_provider(adapter)
    issue = provider.create_issue("o/r", "child", "body", ["a"])
    assert issue.title == "child" and issue.milestone is None
    provider.create_issue("o/r", "child", "body", ["a"], milestone=None)
    with pytest.raises(HostingNotSupported, match="create_issue with milestone"):
        provider.create_issue("o/r", "child", "body", ["a"], milestone=7)
    assert adapter.created == [("o/r", "child", "body", ["a"]), ("o/r", "child", "body", ["a"])]


class PropertyProvider(DuckProvider):
    """Port members need not be methods: a property is the adapter's own answer."""

    @property
    def has_credentials(self):
        return False


def test_wrapper_reads_the_adapter_on_every_access_and_survives_copying(monkeypatch):
    import copy

    from fabrikant.hosting.compat import CompatProvider, as_provider

    adapter = DuckProvider()
    wrapped = as_provider(adapter)
    adapter.add_labels = lambda ref, number, labels: "patched"  # pyright: ignore[reportAttributeAccessIssue]
    assert wrapped.add_labels("o/r", 1, []) == "patched"  # type: ignore[func-returns-value]
    assert as_provider(PropertyProvider()).has_credentials() is False
    clone = copy.deepcopy(wrapped)
    assert clone.adapter_name == "DuckProvider"
    with pytest.raises(AttributeError):
        CompatProvider.__new__(CompatProvider).anything  # noqa: B018


def test_retry_keeps_the_chain_when_credentials_are_a_property(monkeypatch):
    """A property answer must not read as "the pull request is gone" (a TypeError there ended the chain)."""
    monkeypatch.setattr(registry_mod, "_REGISTRY", dict(registry_mod._REGISTRY))
    registry_mod.register_provider(HOSTING, lambda repo, spec, role: PropertyProvider())  # pyright: ignore[reportArgumentType]
    assert retry_chains._load_item(SPEC, "o/r", "pr", 7) == (None, True)  # no credentials: transient


def test_pr_step_without_labels_needs_no_label_operation(provider):
    """A provider with only the core operations (and `list_prs`) can run the `pr` step."""
    with spec_context(SPEC):
        result = _step_pr({}, {"repo": "o/r", "head": "work", "base": "main"})
    assert result["ok"], result


def test_old_provider_issue_has_unknown_author(provider):
    issue = provider.create_issue("o/r", "hello")
    assert issue.author == ""
    assert issue.is_authored_by("") is False
