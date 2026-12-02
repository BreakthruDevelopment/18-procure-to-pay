"""`p2p/demo/config.py` claims to be one of only two modules in the package that read the
environment. That claim is load-bearing -- it is the reason a reader can tell what a run
depends on by reading one file -- so it is asserted rather than asserted *about*.

The scan is AST-based, not textual: `config.py`'s own docstring says `os.environ`, and a
`grep` for it would count prose as a read. The detector is itself tested below, on sources
where the answer is known, because a scanner that finds nothing and a scanner that looks at
nothing are the same green tick.

**It is a tripwire for the spellings people actually write, not a proof.** It matches
`os.environ`, `os.environb`, `os.getenv` and `from os import ...`; it does not see
`import os as o`, `getattr(os, "environ")`, `from os import *`, `__import__("os")` or
`posix.environ`, and it scans `p2p/` only, not `erp/` or `scripts/`. A reader who wants the
guarantee rather than the tripwire has to read the two modules. What this catches is the
ordinary case: someone adding a third reader the obvious way, and the docstring next door
quietly becoming false again.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Final

PACKAGE: Final = Path(__file__).resolve().parent.parent / "p2p"

#: Where an environment read is allowed to live, as import paths relative to the package.
ALLOWED_READERS: Final = frozenset({"demo/config.py", "serve/server.py"})


def _reads_environment(source: str) -> bool:
    """True if the module *executes* an environment read. Prose and comments do not count."""
    names = {"environ", "environb", "getenv"}
    for node in ast.walk(ast.parse(source)):
        # `os.environ`, `os.environb`, `os.getenv(...)`
        if (
            isinstance(node, ast.Attribute)
            and node.attr in names
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
        ):
            return True
        # `from os import environ` (or `getenv`), however it is then spelled at the call site
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "os"
            and any(alias.name in names for alias in node.names)
        ):
            return True
    return False


def test_the_detector_finds_a_read_and_ignores_prose() -> None:
    """Guard on the guard: the assertion below is worthless if either half of this fails."""
    assert _reads_environment("import os\nx = os.environ['A']\n")
    assert _reads_environment("import os\nx = os.getenv('A')\n")
    assert _reads_environment("from os import environ\nx = environ['A']\n")
    # A docstring that merely names it, which is exactly what `config.py` does.
    assert not _reads_environment('"""Nothing else reads os.environ."""\nimport os\n')
    assert not _reads_environment("# os.environ\nimport os\nx = os.sep\n")


def test_only_the_two_documented_modules_read_the_environment() -> None:
    """`config.py`'s docstring names `configured_port` as the one exception. Keep it true."""
    readers = {
        path.relative_to(PACKAGE).as_posix()
        for path in sorted(PACKAGE.rglob("*.py"))
        if _reads_environment(path.read_text(encoding="utf-8"))
    }
    assert readers == set(ALLOWED_READERS), (
        "the environment is read somewhere new; either move the read into `Config.from_env` "
        "or amend `p2p/demo/config.py`'s docstring and `ALLOWED_READERS` together"
    )


def test_the_scan_actually_looked_at_the_package() -> None:
    """A path typo would make the set above empty, which `==` alone would not notice."""
    modules = list(PACKAGE.rglob("*.py"))
    assert len(modules) > 10, f"only {len(modules)} modules found under {PACKAGE}"
    for allowed in ALLOWED_READERS:
        assert (PACKAGE / allowed).is_file(), f"{allowed} is not in the package any more"
