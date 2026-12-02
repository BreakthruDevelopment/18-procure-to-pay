# Minimal image: the locked runtime dependencies and the package, nothing else. No credentials are baked in.
# App 17 is a git dependency (pinned by tag in pyproject.toml), so the build stage needs git.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
COPY p2p ./p2p
# The ERP schema and seed are force-included into the wheel from here (see pyproject.toml); without
# this COPY the build stage cannot find them and the image ships a package that cannot open a
# database. The `Container image` job is NOT a required check, so this is verified by hand.
COPY erp ./erp
# `--locked`, not `--frozen`: `--frozen` installs from the lock WITHOUT checking it still
# matches pyproject.toml, so a dependency added and never relocked builds an image silently
# missing it, and the break first shows up as an import error after deploy. `ci.yml` makes the
# same distinction, for the same reason.
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim AS runner
# PORT is read by `p2p serve`. `30-apps-infra/stacks/aws/main.tf` sets AWS_LWA_PORT=3000 and no
# PORT, so this default is what the server actually listens on in the deployed function; a test
# asserts it equals the EXPOSE below.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH PORT=3000
COPY --from=build /opt/venv /opt/venv

# The Lambda Web Adapter implements the Lambda Runtime API and proxies each invoke to the HTTP
# server above. `stacks/aws` deploys every app as a `package_type = "Image"` Lambda with no
# `image_config`, so without this extension the function fails init on every invoke; nothing
# else in this image speaks that API. The binary is inert on every other platform, so the one
# image still serves Azure, Google Cloud and Oracle unchanged.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:0.9.1 /lambda-adapter /opt/extensions/lambda-adapter

# `COPY --from` an external image is the one step in this build that could hand over a
# wrong-architecture binary, and it would not show up until the deployed arm64 function failed
# init: CI builds this image on amd64. So read the adapter's own ELF header here, in the build
# that produced it. `e_machine` is 2 bytes little-endian at offset 18: 62 (0x3E) is x86-64,
# 183 (0xB7) is aarch64. A mismatch fails publish.yml's arm64 job, and because `merge` has
# `needs: build` no tag is created at all, so a bad image cannot reach ECR.
ARG TARGETARCH
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) want=62 ;; \
      arm64) want=183 ;; \
      *) echo "adapter check: unsupported TARGETARCH ${TARGETARCH:-unset}" >&2; exit 1 ;; \
    esac; \
    got=$(od -An -tu2 -j18 -N2 /opt/extensions/lambda-adapter | tr -d ' \n'); \
    if [ "$got" != "$want" ]; then \
      echo "adapter check: ELF e_machine $got, expected $want for $TARGETARCH" >&2; exit 1; \
    fi; \
    test -x /opt/extensions/lambda-adapter

# Lambda rejects a symlinked entry point, and `--no-editable` is what keeps the console script a
# real file rather than a link into the project. Kept out of the RUN above on purpose: a comment
# line inside a backslash continuation is parser-dependent, and this build is never exercised
# locally -- there is no Docker daemon in the agent sessions that write this file.
RUN test -f /opt/venv/bin/p2p && test ! -L /opt/venv/bin/p2p

RUN useradd --system --uid 10001 app
USER app
EXPOSE 3000
# Absolute, not ["p2p"]: Lambda's default PATH is /usr/local/bin:/usr/bin/:/bin:/opt/bin and
# /opt/venv/bin is not on it under any reading, so a bare name depends on whether the runtime
# resolves the command against the image's merged environment -- unobservable without deploying.
ENTRYPOINT ["/opt/venv/bin/p2p"]
# Serve, not --version: a command that prints a line and exits gives the adapter nothing to
# proxy to, and the function never becomes ready.
CMD ["serve"]
