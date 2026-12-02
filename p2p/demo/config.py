"""Environment configuration for the demo and the live Bedrock path.

Every value a *run* depends on is read once, here, so what it depends on is in one
place. The Bedrock profile id is never a literal at a call site.

There is one other reader in the package, named here rather than left to be found:
`p2p.serve.server.configured_port` reads `PORT`. It stays there on purpose. `PORT` is
the deployed server's own concern -- `30-apps-infra/stacks/aws/main.tf` sets
`AWS_LWA_PORT` and no `PORT`, so the image's `ENV PORT=3000` is what it resolves -- and
a malformed value there is a `ValidationFailed`. Reading it in `Config.from_env` would
hand that failure to every command that loads a config, so an offline demo run that
never listens would die of a port it ignores. `tests/test_config.py` asserts those two
modules are the only readers, so this paragraph goes stale only with the suite red.

The profile id has no default. The project records the model (Claude Sonnet 4.6),
the region (us-east-2) and that the Global Anthropic inference profile is the route;
the identifier itself is configuration. A live run without it is a validation
failure, and the replay path never asks.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from p2p.core.errors import ValidationFailed

#: Recorded in the track spec: the second AWS account, us-east-2.
DEFAULT_REGION = "us-east-2"

DATABASE_VAR = "P2P_DATABASE"
PROFILE_VAR = "P2P_BEDROCK_PROFILE_ID"
REGION_VAR = "P2P_REGION"
VERSION_VAR = "APP_VERSION"


@dataclass(frozen=True, slots=True)
class Config:
    """What a demo or health check reads from its environment."""

    database_path: Path | None
    region: str = DEFAULT_REGION
    bedrock_profile_id: str | None = None
    app_version: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        values = os.environ if env is None else env
        database = values.get(DATABASE_VAR, "").strip()
        profile = values.get(PROFILE_VAR, "").strip()
        region = values.get(REGION_VAR, "").strip() or DEFAULT_REGION
        version = values.get(VERSION_VAR, "").strip()
        return cls(
            database_path=Path(database) if database else None,
            region=region,
            bedrock_profile_id=profile or None,
            app_version=version or None,
        )

    def live_model_reference(self) -> str:
        """The model identifier for `--live`, or a validation failure if it is missing."""
        if self.bedrock_profile_id is None:
            raise ValidationFailed("P2P_BEDROCK_PROFILE_ID is required for a live run")
        return self.bedrock_profile_id
