"""Which image tag `30-apps-infra/apps.yaml` pins for one app.

The live smoke has to assert *which* build answered, or it cannot tell a fresh deploy
from a stale one -- `scripts/smoke.sh --url ... --version <tag>` is what makes that
difference, and this is where the expected tag comes from. Reading it from `apps.yaml`
rather than hard-coding it keeps the check honest after the next re-pin: `apps.yaml` is
what the deployer acts on, so it is also what "should be live" means.

Deliberately not YAML-library parsing: a runner may or may not have PyYAML, and the
failure mode of adding a dependency to a check is a check that cannot run. The parse
is instead narrow and strict, and **every** ambiguity is an error rather than a guess.
A silent `None` here would degrade the smoke to the version-blind check it exists to
replace, which is this project's recurring defect; so there is no "not found, carry
on" path out of this module.

The scoping bug worth naming, because it is the easy one to write: `apps.yaml` lists
many apps, each with its own `tag:`, so a search for `tag:` that is not bounded by the
*one* list item whose `name:` matches will happily return a neighbour's tag -- a check
that passes while asserting the wrong thing. `_item_blocks` is what bounds it, and
`tests/test_pinned_tag.py` pins that behaviour with a fixture whose neighbour carries a
different tag.
"""

from __future__ import annotations

import re
import sys
from typing import Final

#: `sha-<short commit>`, as `publish.yml` pushes and `stacks/aws/main.tf` passes to
#: `APP_VERSION`. Anything else -- a floating `latest`, an empty value, a quoted blank --
#: is refused: the smoke's whole point is naming an exact build.
TAG_RE: Final = re.compile(r"^sha-[0-9a-f]{7,40}$")

_NAME_RE: Final = re.compile(r"^(?P<indent> *)-\s+name:\s*(?P<value>\S+)\s*$")
_TAG_RE: Final = re.compile(r"^\s+tag:\s*(?P<value>\S+)\s*$")


class PinnedTagError(Exception):
    """The file does not pin exactly one usable tag for the app asked about."""


def _strip(value: str) -> str:
    """YAML quoting, as far as this file ever uses it."""
    return value.strip().strip("\"'")


def _item_blocks(text: str, app: str) -> list[list[str]]:
    """The lines of each `- name: <app>` list item, bounded by the next item at its indent.

    The bound is what keeps a neighbour's `tag:` out. An item ends at the next line that
    starts a list item at the same indentation -- not at the next `tag:`, and not at the
    end of file.
    """
    lines = text.splitlines()
    blocks: list[list[str]] = []
    for index, line in enumerate(lines):
        match = _NAME_RE.match(line)
        if match is None or _strip(match.group("value")) != app:
            continue
        indent = len(match.group("indent"))
        block = [line]
        for following in lines[index + 1 :]:
            opener = _NAME_RE.match(following)
            if opener is not None and len(opener.group("indent")) <= indent:
                break
            # A dedent out of the item ends it too: a top-level key after the list.
            stripped = following.strip()
            if stripped and not following.startswith(" " * (indent + 1)):
                break
            block.append(following)
        blocks.append(block)
    return blocks


def pinned_tag(text: str, app: str) -> str:
    """The tag `apps.yaml` pins for `app`. Raises `PinnedTagError` on any ambiguity."""
    blocks = _item_blocks(text, app)
    if not blocks:
        raise PinnedTagError(f"no app named {app!r} in apps.yaml")
    if len(blocks) > 1:
        raise PinnedTagError(f"{len(blocks)} entries named {app!r} in apps.yaml; expected one")
    tags = [_strip(m.group("value")) for m in map(_TAG_RE.match, blocks[0]) if m is not None]
    if not tags:
        raise PinnedTagError(f"the {app!r} entry in apps.yaml pins no tag")
    if len(tags) > 1:
        raise PinnedTagError(f"the {app!r} entry in apps.yaml pins {len(tags)} tags: {tags}")
    tag = tags[0]
    if not TAG_RE.match(tag):
        raise PinnedTagError(f"{app!r} pins {tag!r}, which is not a sha-<commit> tag")
    return tag


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: pinned_tag.py <app-name>  (apps.yaml on stdin)", file=sys.stderr)
        return 2
    try:
        print(pinned_tag(sys.stdin.read(), argv[1]))
    except PinnedTagError as error:
        print(f"pinned_tag: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
