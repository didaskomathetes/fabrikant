"""The ``FABRIKANT_GIT_PUSH_MAX_CHARS`` server setting (issue #345)."""

from __future__ import annotations

import logging

import pytest

from fabrikant import config


def test_default_is_the_former_constant():
    assert config.DEFAULT_GIT_PUSH_MAX_CHARS == 200_000
    assert config.configured_git_push_max_chars({}) == 200_000
    assert config.configured_git_push_max_chars({config.GIT_PUSH_MAX_CHARS_ENV: "  "}) == 200_000


def test_positive_whole_number_is_used():
    assert config.configured_git_push_max_chars({config.GIT_PUSH_MAX_CHARS_ENV: " 250000 "}) == 250_000


@pytest.mark.parametrize("raw", ["0", "-1", "+5", "1.5", "1e3", "abc", "123abc"])
def test_invalid_value_is_reported_and_keeps_the_default(raw, caplog):
    with caplog.at_level(logging.WARNING):
        assert config.configured_git_push_max_chars({config.GIT_PUSH_MAX_CHARS_ENV: raw}) == 200_000
    assert "FABRIKANT_GIT_PUSH_MAX_CHARS" in caplog.text
    assert raw in caplog.text


def test_registered_as_server_setting():
    entry = config.find_env_var("FABRIKANT_GIT_PUSH_MAX_CHARS")
    assert entry is not None
    assert entry.area is config.EnvArea.SERVER
    assert entry.default == "`200000`"
    assert "stored requests" in entry.description and "diff to approve" in entry.description
