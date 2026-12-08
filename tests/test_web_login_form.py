"""The login form carries the attributes browser password managers use to recognise it.

Chrome (and other managers) find a login form by ``name``/``type`` and the
``autocomplete`` tokens; without them they neither offer to save nor fill the
credentials. Dropping one of these attributes fails silently in the browser,
so this test keeps them in place.
"""

from html.parser import HTMLParser

import pytest

from fabrikant import config

LOGIN_FORM_ID = "loginform"


class _FormInputs(HTMLParser):
    """Collect the attributes of every ``<input>`` inside one ``<form id=...>``."""

    def __init__(self, form_id: str) -> None:
        super().__init__()
        self._form_id = form_id
        self._inside = False
        self.form: dict[str, str | None] = {}
        self.inputs: dict[str, dict[str, str | None]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "form":
            self._inside = attributes.get("id") == self._form_id
            if self._inside:
                self.form = attributes
        elif tag == "input" and self._inside and attributes.get("id"):
            self.inputs[str(attributes["id"])] = attributes

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._inside = False


@pytest.fixture(scope="module")
def login_form() -> _FormInputs:
    parser = _FormInputs(LOGIN_FORM_ID)
    parser.feed((config.WEB_DIR / "index.html").read_text(encoding="utf-8"))
    return parser


@pytest.fixture(scope="module")
def login_inputs(login_form) -> dict[str, dict[str, str | None]]:
    return login_form.inputs


def test_a_native_submit_never_puts_the_credentials_in_the_url(login_form):
    assert login_form.form.get("method") == "post"
    assert login_form.form.get("action") == "/api/login"


@pytest.mark.parametrize(
    ("input_id", "expected"),
    [
        ("login-user", {"name": "username", "type": "text", "autocomplete": "username"}),
        ("login-pass", {"name": "password", "type": "password", "autocomplete": "current-password"}),
    ],
)
def test_login_inputs_are_recognisable_by_password_managers(login_inputs, input_id, expected):
    attributes = login_inputs[input_id]
    assert {key: attributes.get(key) for key in expected} == expected


def test_login_form_has_exactly_the_two_credential_inputs(login_inputs):
    assert set(login_inputs) == {"login-user", "login-pass"}
