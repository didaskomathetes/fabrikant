from fabrikant.hosting.base import Issue
from fabrikant.steps.issue_lookup import IssueLookup


def _issue(number: int, *, pr: bool = False, author: str = "") -> Issue:
    return Issue(number=number, title="", body="", state="open", labels=[], url="", is_pr=pr, author=author)


class _Provider:
    def __init__(self, pages: list[list[Issue]]) -> None:
        self.pages = pages
        self.calls: list[dict] = []

    def list_issues(self, repo, **kwargs):
        self.calls.append({"repo": repo, **kwargs})
        return self.pages[kwargs["page"] - 1]


def test_lookup_paginates_skips_prs_and_keeps_host_order():
    provider = _Provider(
        [
            [_issue(3, pr=True), _issue(1), _issue(2)],
            [_issue(4)],
        ]
    )
    lookup = IssueLookup(
        provider,  # type: ignore[arg-type]
        "o/r",
        state="all",
        labels=["alert"],
        per_page=3,
        max_pages=5,
    )
    assert [issue.number for issue in lookup] == [1, 2, 4]
    assert lookup.truncated is False
    assert provider.calls == [
        {
            "repo": "o/r",
            "state": "all",
            "labels": ["alert"],
            "sort": "updated",
            "direction": "desc",
            "page": 1,
            "per_page": 3,
        },
        {
            "repo": "o/r",
            "state": "all",
            "labels": ["alert"],
            "sort": "updated",
            "direction": "desc",
            "page": 2,
            "per_page": 3,
        },
    ]


def test_lookup_author_filter_ignores_unknown_author():
    provider = _Provider([[_issue(1, author="Alice"), _issue(2, author=""), _issue(3, author="bob")]])
    lookup = IssueLookup(provider, "o/r", per_page=10, max_pages=1, author="alice")  # type: ignore[arg-type]
    assert [issue.number for issue in lookup] == [1]

    provider = _Provider([[_issue(1, author="Alice"), _issue(2, author="")]])
    lookup = IssueLookup(provider, "o/r", per_page=10, max_pages=1, author="")  # type: ignore[arg-type]
    assert list(lookup) == []


def test_lookup_truncated_at_page_limit():
    provider = _Provider([[_issue(1), _issue(2)], [_issue(3), _issue(4)], [_issue(5)]])
    lookup = IssueLookup(provider, "o/r", per_page=2, max_pages=2)  # type: ignore[arg-type]
    assert [issue.number for issue in lookup] == [1, 2, 3, 4]
    assert lookup.truncated is True
    assert [call["page"] for call in provider.calls] == [1, 2]


def test_lookup_truncated_even_when_last_page_has_only_prs():
    provider = _Provider([[_issue(1, pr=True), _issue(2, pr=True)]])
    lookup = IssueLookup(provider, "o/r", per_page=2, max_pages=1)  # type: ignore[arg-type]
    assert list(lookup) == []
    assert lookup.truncated is True
    assert len(provider.calls) == 1


def test_lookup_short_page_is_not_truncated():
    provider = _Provider([[_issue(1)]])
    lookup = IssueLookup(provider, "o/r", per_page=2, max_pages=5)  # type: ignore[arg-type]
    assert [issue.number for issue in lookup] == [1]
    assert lookup.truncated is False
    assert len(provider.calls) == 1


def test_lookup_with_no_pages_never_calls_provider():
    provider = _Provider([[_issue(1)]])
    lookup = IssueLookup(provider, "o/r", per_page=1, max_pages=0)  # type: ignore[arg-type]
    assert list(lookup) == []
    assert lookup.truncated is False
    assert provider.calls == []
    assert iter(lookup) is lookup
