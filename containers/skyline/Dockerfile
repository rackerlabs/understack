# syntax=docker/dockerfile:1

ARG OPENSTACK_VERSION="required_argument"

# The console is static JavaScript, so it is built once on the build host
# whatever the target platform. Node 16 (gallium) is what upstream uses to
# publish its tarballs.
FROM --platform=$BUILDPLATFORM docker.io/library/node:16-bookworm AS console

# renovate: name=openstack/skyline-console repo=https://github.com/openstack/skyline-console.git branch=stable/2026.2
ARG SKYLINE_CONSOLE_GIT_REF=9b839364f58a849e0a7d8e9b5b7c73a564b65cc3
ADD --keep-git-dir=true https://github.com/openstack/skyline-console.git#${SKYLINE_CONSOLE_GIT_REF} /src/skyline-console
WORKDIR /src/skyline-console
RUN git fetch --unshallow --tags
RUN --mount=type=cache,target=/usr/local/share/.cache/yarn \
    yarn install --frozen-lockfile --network-timeout 600000
RUN rm -rf skyline_console/static && \
    yarn run build && \
    git rev-parse HEAD > skyline_console/static/commit_id.txt && \
    rm -rf node_modules

ARG OPENSTACK_VERSION="required_argument"
FROM quay.io/airshipit/venv_builder:${OPENSTACK_VERSION}-ubuntu_resolute AS build

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        git \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# renovate: name=openstack/skyline-apiserver repo=https://github.com/rackerlabs/skyline-apiserver.git branch=understack/2026.2
ARG SKYLINE_APISERVER_GIT_REF=c0b7ff59a165eb2f1ddfef320d02fbd24d451c37
ADD --keep-git-dir=true https://github.com/rackerlabs/skyline-apiserver.git#${SKYLINE_APISERVER_GIT_REF} /src/skyline-apiserver
RUN git -C /src/skyline-apiserver fetch --unshallow --tags

COPY --from=console /src/skyline-console /src/skyline-console

RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      --upgrade \
      --constraint /upper-constraints.txt \
        /src/skyline-apiserver \
        /src/skyline-console

ARG OPENSTACK_VERSION="required_argument"
FROM quay.io/airshipit/skyline:${OPENSTACK_VERSION}-ubuntu_resolute AS final

RUN rm -rf /var/lib/openstack
COPY --from=build --link /var/lib/openstack /var/lib/openstack
