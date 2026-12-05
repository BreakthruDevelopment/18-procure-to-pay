"""`scripts/pinned_tag.py` is what makes the live smoke name a build, so it is tested like code.

Two questions of every check (this repo has been bitten by both halves): can it fail,
and can it pass? The fixtures below are built so that a parser with the obvious
scoping bug -- searching the whole file for `tag:` instead of the one matching list
item -- goes red on `test_neighbour_tag_is_not_returned`, and so that every refusal
path is reached rather than asserted about in prose.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Final

import pytest

_MODULE_PATH: Final = Path(__file__).resolve().parent.parent / "scripts" / "pinned_tag.py"

_spec = importlib.util.spec_from_file_location("pinned_tag", _MODULE_PATH)
assert _spec is not None and _spec.loader is not None
pinned_tag_module = importlib.util.module_from_spec(_spec)
sys.modules["pinned_tag"] = pinned_tag_module
_spec.loader.exec_module(pinned_tag_module)

pinned_tag = pinned_tag_module.pinned_tag
PinnedTagError = pinned_tag_module.PinnedTagError

#: Shaped like the real `apps.yaml`: a list of apps under one key, each with its own tag.
#: `procure-to-pay` sits *between* two neighbours that pin different tags, so an unscoped
#: parse returns the wrong one whichever direction it searches.
APPS_YAML: Final = """\
apps:
  - name: enablement-kit
    title: Enablement Kit
    clouds: [aws]
    image: ghcr.io/breakthrudevelopment/19-enablement-kit
    tag: sha-1111111
    domain: app19.breakthruventures.ai
    ai: demo
  - name: procure-to-pay
    title: Procure-to-Pay
    clouds: [aws]
    image: ghcr.io/breakthrudevelopment/18-procure-to-pay
    tag: sha-520b083
    domain: app18.breakthruventures.ai
    ai: demo
  - name: discovery-workbench
    title: Discovery Workbench
    clouds: [aws]
    image: ghcr.io/breakthrudevelopment/20-discovery-workbench
    tag: sha-2222222
    domain: app20.breakthruventures.ai
    ai: demo
"""


def test_returns_the_pinned_tag() -> None:
    assert pinned_tag(APPS_YAML, "procure-to-pay") == "sha-520b083"


def test_neighbour_tag_is_not_returned() -> None:
    """The scoping test. Each app must get its own tag, not the file's first or last."""
    assert pinned_tag(APPS_YAML, "enablement-kit") == "sha-1111111"
    assert pinned_tag(APPS_YAML, "discovery-workbench") == "sha-2222222"


def test_absent_app_is_an_error() -> None:
    with pytest.raises(PinnedTagError, match="no app named"):
        pinned_tag(APPS_YAML, "not-an-app")


def test_app_with_no_tag_is_an_error() -> None:
    """A deploy entry can legitimately exist before it pins a tag; the smoke cannot guess."""
    text = APPS_YAML.replace("    tag: sha-520b083\n", "")
    with pytest.raises(PinnedTagError, match="pins no tag"):
        pinned_tag(text, "procure-to-pay")


def test_duplicate_entries_are_an_error() -> None:
    with pytest.raises(PinnedTagError, match="entries named"):
        pinned_tag(APPS_YAML + APPS_YAML.split("apps:\n", 1)[1], "procure-to-pay")


@pytest.mark.parametrize("bad", ["latest", "sha-ZZZZZZZ", "sha-123", '""'])
def test_a_tag_that_is_not_a_commit_is_an_error(bad: str) -> None:
    """`APP_VERSION` is the tag, so a floating tag would make the version assertion meaningless."""
    text = APPS_YAML.replace("sha-520b083", bad)
    with pytest.raises(PinnedTagError):
        pinned_tag(text, "procure-to-pay")


def test_quoted_values_are_accepted() -> None:
    text = APPS_YAML.replace("tag: sha-520b083", 'tag: "sha-520b083"').replace(
        "- name: procure-to-pay", '- name: "procure-to-pay"'
    )
    assert pinned_tag(text, "procure-to-pay") == "sha-520b083"
