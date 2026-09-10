"""Spec parsing and the guard rails on what a project may ask for."""

import pytest

from testguard.errors import SpecError
from testguard.spec import NetworkMode, SuiteType, load_spec

MINIMAL = """
version: 1
name: demo
suites:
  - name: unit
    image: python:3.12-slim
    command: pytest
"""


def write(tmp_path, content, filename="testguard.yml"):
    (tmp_path / filename).write_text(content)
    return tmp_path


def test_loads_a_minimal_spec(tmp_path):
    spec = load_spec(write(tmp_path, MINIMAL))

    assert spec.name == "demo"
    suite = spec.suite("unit")
    assert suite.image == "python:3.12-slim"
    assert suite.network is NetworkMode.NONE, "no network unless asked for"
    assert suite.type is SuiteType.UNIT
    assert suite.timeout == 600


def test_yaml_extension_is_also_accepted(tmp_path):
    assert load_spec(write(tmp_path, MINIMAL, "testguard.yaml")).name == "demo"


def test_missing_spec_points_at_the_fix(tmp_path):
    with pytest.raises(SpecError, match="testguard init"):
        load_spec(tmp_path)


def test_malformed_yaml_names_the_file(tmp_path):
    with pytest.raises(SpecError, match="not valid YAML"):
        load_spec(write(tmp_path, "name: [unclosed"))


def test_empty_spec_is_rejected(tmp_path):
    with pytest.raises(SpecError, match="empty"):
        load_spec(write(tmp_path, ""))


def test_unsupported_version_is_rejected(tmp_path):
    with pytest.raises(SpecError, match="unsupported spec version"):
        load_spec(write(tmp_path, MINIMAL.replace("version: 1", "version: 99")))


def test_duplicate_suite_names_are_rejected(tmp_path):
    doubled = MINIMAL + """
  - name: unit
    image: node:20
    command: npm test
"""
    with pytest.raises(SpecError, match="duplicate suite names"):
        load_spec(write(tmp_path, doubled))


def test_a_spec_needs_at_least_one_suite(tmp_path):
    with pytest.raises(SpecError):
        load_spec(write(tmp_path, "version: 1\nname: demo\nsuites: []\n"))


def test_credential_shaped_env_vars_are_refused(tmp_path):
    """The sandbox runs untrusted code; it must never be handed a secret."""
    with_secret = MINIMAL + """
    env:
      AWS_SECRET_ACCESS_KEY: hunter2
"""
    with pytest.raises(SpecError, match="looks like a credential"):
        load_spec(write(tmp_path, with_secret))


def test_ordinary_env_vars_are_fine(tmp_path):
    with_env = MINIMAL + """
    env:
      DJANGO_SETTINGS_MODULE: app.settings.test
"""
    spec = load_spec(write(tmp_path, with_env))
    assert spec.suite("unit").env["DJANGO_SETTINGS_MODULE"] == "app.settings.test"


def test_suite_names_must_be_slug_like(tmp_path):
    with pytest.raises(SpecError):
        load_spec(write(tmp_path, MINIMAL.replace("name: unit", "name: 'unit suite!'")))


def test_ui_suites_get_a_service_network(tmp_path):
    ui = MINIMAL.replace("command: pytest", "command: pytest\n    type: ui")
    suite = load_spec(write(tmp_path, ui)).suite("unit")

    assert suite.type is SuiteType.UI
    assert suite.needs_test_network, "the browser is unreachable without one"


def test_setup_network_is_revoked_before_tests(tmp_path):
    setup_net = MINIMAL.replace("command: pytest", "command: pytest\n    network: setup")
    suite = load_spec(write(tmp_path, setup_net)).suite("unit")

    assert suite.needs_setup_network
    assert not suite.needs_test_network


def test_unknown_suite_lookup_lists_what_exists(tmp_path):
    spec = load_spec(write(tmp_path, MINIMAL))
    with pytest.raises(SpecError, match="have: unit"):
        spec.suite("nope")
