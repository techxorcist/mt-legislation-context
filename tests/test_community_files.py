"""The community files: issue forms, CONTRIBUTING.md and SECURITY.md.

GitHub drops a malformed issue form from the chooser without saying so, and
with blank issues off that would leave a reporter no way in.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / ".github" / "ISSUE_TEMPLATE"
FORMS = sorted(p.name for p in TEMPLATES.glob("*.yml") if p.name != "config.yml")

# The element types GitHub's issue-forms schema accepts.
ELEMENT_TYPES = {"markdown", "input", "textarea", "dropdown", "checkboxes"}


def _load(name: str) -> dict:
    return yaml.safe_load((TEMPLATES / name).read_text())


def test_the_expected_forms_exist():
    assert {"data-accuracy.yml", "bug.yml"} <= set(FORMS)


@pytest.mark.parametrize("name", FORMS)
def test_issue_form_has_the_keys_github_requires(name: str):
    form = _load(name)
    for key in ("name", "description", "body"):
        assert form.get(key), f"{name} is missing {key!r}"

    ids, labels = [], []
    for element in form["body"]:
        assert element["type"] in ELEMENT_TYPES
        attributes = element["attributes"]
        if element["type"] == "markdown":
            assert attributes["value"]
            continue
        assert re.fullmatch(r"[A-Za-z0-9_-]+", element["id"])
        ids.append(element["id"])
        labels.append(attributes["label"])
        if element["type"] == "checkboxes":
            assert attributes["options"]
        if element["type"] == "dropdown":
            options = attributes["options"]
            assert options
            # Unquoted Yes/No/On/Off parse as booleans, and GitHub reserves
            # "None"; either one gets the whole form rejected.
            assert all(isinstance(o, str) and o for o in options), options
            assert len(options) == len(set(options)), options
            assert "none" not in {o.lower() for o in options}
    assert ids, f"{name} asks for nothing"
    assert len(ids) == len(set(ids)), f"{name} repeats an id"
    assert len(labels) == len(set(labels)), f"{name} repeats a label"


def test_data_accuracy_form_requires_what_triage_needs():
    required = {
        element["id"]
        for element in _load("data-accuracy.yml")["body"]
        if element.get("validations", {}).get("required")
    }
    assert {"session", "item", "shown", "official", "source_url", "observed"} <= required


def test_issue_chooser_links_the_private_report_form():
    config = _load("config.yml")
    assert config["blank_issues_enabled"] is False
    assert any(
        link["url"].endswith("/security/advisories/new")
        for link in config["contact_links"]
    )


def test_contributing_states_the_data_rule():
    text = " ".join((ROOT / "CONTRIBUTING.md").read_text().split())
    assert (
        "A pull request that changes any file under `data/`, including "
        "`data/annotations/`, is closed unread" in text
    )


@pytest.mark.parametrize("name", ["README.md", "CONTRIBUTING.md"])
def test_corrections_policy_admits_removal_by_the_maintainer(name: str):
    # A scrape never deletes a bill file, so some wrong records can only be
    # removed by hand. The published policy must not say that never happens.
    text = " ".join((ROOT / name).read_text().split())
    assert (
        "Where neither can remove a wrong record, the maintainer removes it in "
        "a commit of its own that says so." in text
    )
    assert "never by editing" not in text
    assert "written only by the pipeline" not in text


@pytest.mark.parametrize("name", ["SECURITY.md", "CONTRIBUTING.md"])
def test_public_contact_is_the_support_address(name: str):
    addresses = set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.]*\w", (ROOT / name).read_text()))
    assert addresses == {"support@techxorcist.net"}
