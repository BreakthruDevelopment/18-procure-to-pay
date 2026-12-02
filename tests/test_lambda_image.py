"""The Dockerfile's runner stage is the deployed contract, so it is checked like code.

`30-apps-infra/stacks/aws` runs this image as a `package_type = "Image"` Lambda behind the
Lambda Web Adapter, with `architectures = ["arm64"]`, `AWS_LWA_PORT = "3000"` and no
`image_config`. Everything the function needs to start therefore lives in the image itself, and
nothing in the Python suite would notice if it stopped: the break appears as a function that
fails init on every invoke, visible only in that account's CloudWatch after a deploy.

**Comment lines are stripped before any of this is matched.** A directive that is commented out
is not in the image, and an earlier version of a check like this in app 20 went green against a
commented-out adapter. `_directives()` is what makes the difference, so it is tested too.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

from p2p.cli import build_parser
from p2p.serve.server import DEFAULT_PORT

DOCKERFILE = Path(__file__).resolve().parent.parent / "Dockerfile"

ADAPTER_VERSION = "0.9.1"

#: ELF `e_machine`, 2 bytes little-endian at offset 18: 62 (0x3E) x86-64, 183 (0xB7) aarch64.
ELF_MACHINE: Final = {"amd64": 62, "arm64": 183}


def _directives(text: str) -> list[str]:
    """The Dockerfile's instructions, comments removed and continuations joined."""
    kept = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    joined = "\n".join(kept).replace("\\\n", " ")
    return [re.sub(r"\s+", " ", line).strip() for line in joined.splitlines() if line.strip()]


def _runner_stage() -> list[str]:
    """The directives from `FROM ... AS runner` onwards."""
    directives = _directives(DOCKERFILE.read_text(encoding="utf-8"))
    starts = [i for i, line in enumerate(directives) if re.match(r"FROM .* AS runner$", line)]
    assert len(starts) == 1, "the Dockerfile does not declare exactly one `AS runner` stage"
    return directives[starts[0] :]


def test_comment_stripping_actually_strips() -> None:
    """Guard on the guard: every check below is worthless if this does not hold."""
    assert _directives('# CMD ["serve"]\nCMD ["other"]\n') == ['CMD ["other"]']
    assert _directives("RUN a \\\n  && b\n") == ["RUN a && b"]
    assert _directives("  # indented\nUSER app\n") == ["USER app"]


def test_the_lambda_adapter_is_copied_from_the_pinned_image() -> None:
    copies = [
        line for line in _runner_stage() if line.startswith("COPY ") and "lambda-adapter" in line
    ]
    assert len(copies) == 1, "the runner stage does not copy the Lambda Web Adapter exactly once"
    copy = copies[0]
    assert f"aws-lambda-adapter:{ADAPTER_VERSION}" in copy, "the adapter image is not pinned"
    # The runtime only loads extensions from this directory.
    assert copy.rstrip().endswith("/opt/extensions/lambda-adapter"), (
        "the adapter must land at /opt/extensions/lambda-adapter"
    )


def test_the_adapter_is_copied_before_the_image_drops_privileges() -> None:
    """A COPY after `USER` lands unreadable-by-root and loses its exec bit."""
    stage = _runner_stage()
    adapter = next(i for i, line in enumerate(stage) if "lambda-adapter" in line)
    user = next(i for i, line in enumerate(stage) if line.startswith("USER "))
    assert adapter < user


def _adapter_arch_arms(stage: str) -> list[tuple[str, int]]:
    """The `case` arms of the adapter's ELF check, in order: `TARGETARCH`, the `e_machine`.

    A list rather than a mapping because a duplicated arm collapses silently into a dict,
    and `case` applies the first match -- so the count is part of what is asserted.
    """
    return [(arch, int(want)) for arch, want in re.findall(r"(\w+)\)\s*want=(\d+)", stage)]


def test_the_adapter_architecture_is_asserted_in_the_build() -> None:
    """CI builds amd64; the deploy runs arm64. The ELF check is the only thing that spans both."""
    stage = " ".join(_runner_stage())
    assert "ARG TARGETARCH" in stage
    assert "e_machine" in stage, "no ELF architecture check on the copied adapter"
    # The *mapping*, not the presence of two numbers: `amd64) want=183` contains both of them
    # too, and that is the build this test exists to fail.
    arms = _adapter_arch_arms(stage)
    assert dict(arms) == ELF_MACHINE, (
        "the Dockerfile's `case` arms do not map amd64->62 and arm64->183"
    )
    assert len(arms) == len(ELF_MACHINE), f"one arm per architecture, got {arms}"
    # And the check must read e_machine itself: two bytes at offset 18, not some other field.
    assert "-j18 -N2" in stage, "the check does not read e_machine's two bytes at offset 18"
    # And `want` must be the thing `got` is compared against. Without this, a build that
    # computes the right expectation and then tests `"$got" != "62"` -- or compares with `=`,
    # failing only when the architecture is *right* -- satisfies every assertion above.
    assert '[ "$got" != "$want" ]' in stage, "the ELF check does not compare got against want"


def test_the_architecture_check_would_notice_a_swap() -> None:
    """Guard on the guard: the assertion above replaced one that passed with these swapped."""
    swapped = 'RUN case "$TARGETARCH" in amd64) want=183 ;; arm64) want=62 ;; esac'
    assert dict(_adapter_arch_arms(swapped)) == {"amd64": 183, "arm64": 62}
    assert dict(_adapter_arch_arms(swapped)) != ELF_MACHINE
    # A deleted arm, too: an arm64 build with no arm from which to take `want`.
    assert dict(_adapter_arch_arms('RUN case "$T" in amd64) want=62 ;; esac')) != ELF_MACHINE
    # A duplicated arm reads correctly as a mapping and is not the arm `case` applies.
    shadowed = 'RUN case "$T" in amd64) want=62 ;; arm64) want=62 ;; arm64) want=183 ;; esac'
    assert dict(_adapter_arch_arms(shadowed)) == ELF_MACHINE, "the dict hides the first arm"
    assert len(_adapter_arch_arms(shadowed)) != len(ELF_MACHINE)
    # And the parser must actually find arms, or every comparison above is `{} != {...}`.
    assert _adapter_arch_arms("RUN true") == []


def test_the_served_port_is_one_number_everywhere() -> None:
    """ENV PORT, EXPOSE and the server's default must agree, or the adapter proxies to nothing."""
    stage = _runner_stage()
    env = next(line for line in stage if line.startswith("ENV ") and "PORT=" in line)
    env_port = re.search(r"\bPORT=(\d+)", env)
    assert env_port is not None
    exposed = [line for line in stage if line.startswith("EXPOSE ")]
    assert len(exposed) == 1, "the runner stage does not EXPOSE exactly one port"
    assert exposed[0].split()[1] == env_port.group(1)
    assert int(env_port.group(1)) == DEFAULT_PORT


def test_the_entrypoint_is_an_absolute_path() -> None:
    """Lambda's default PATH does not include /opt/venv/bin, so a bare name is a coin flip."""
    stage = _runner_stage()
    entrypoint = [line for line in stage if line.startswith("ENTRYPOINT ")]
    assert len(entrypoint) == 1
    words = re.findall(r'"([^"]+)"', entrypoint[0])
    assert words, "ENTRYPOINT is not in exec form"
    assert words[0].startswith("/"), f"ENTRYPOINT {words[0]!r} is not an absolute path"


def test_the_cmd_names_a_real_subcommand_that_serves() -> None:
    """Ties the image's CMD to the CLI: renaming the subcommand fails here, not at deploy."""
    stage = _runner_stage()
    cmd = [line for line in stage if line.startswith("CMD ")]
    assert len(cmd) == 1
    words = re.findall(r'"([^"]+)"', cmd[0])
    assert words == ["serve"], f"CMD is {words!r}; the image must serve, not print and exit"
    # Parse the CMD exactly as the container would, and check where it routes. A renamed or
    # deleted subcommand fails here; so would a CMD that parses but handles nothing.
    parsed = build_parser().parse_args(words)
    handler = getattr(parsed, "handler", None)
    assert handler is not None, "the CLI has no `serve` subcommand for the image's CMD to run"
    assert handler.__module__ == "p2p.serve.command", (
        f"CMD {words!r} routes to {handler.__module__}, not the serve command"
    )


def test_the_image_validates_the_lock_it_installs_from() -> None:
    """`--frozen` installs without checking the lock matches pyproject.toml."""
    directives = _directives(DOCKERFILE.read_text(encoding="utf-8"))
    syncs = [line for line in directives if "uv sync" in line]
    assert syncs, "the Dockerfile no longer installs with uv sync"
    for line in syncs:
        assert "--locked" in line, f"{line!r} must use --locked"
        assert "--frozen" not in line, f"{line!r} must not use --frozen"
