# syntax=docker/dockerfile:1

FROM quay.io/airshipit/cinder:2026.1-ubuntu_noble@sha256:008679877d3ab53f255400dead2943f63e235ee2bb390e4588430cd767f88449 AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d /uv /uvx /bin/

# pbr versions the package from its git history; the commits are enough,
# so skip the trees and blobs (nova's full history is ~10x the size)
# renovate: name=openstack/cinder repo=https://github.com/rackerlabs/cinder.git branch=understack/2026.1
ARG CINDER_GIT_REF=809e5c68c6bf7f84e9b4b8b201e41f1834afbfe2
ADD --keep-git-dir=true https://github.com/rackerlabs/cinder.git#${CINDER_GIT_REF} /src/cinder
RUN git -C /src/cinder fetch --filter=tree:0 --unshallow --tags

COPY python/cinder-understack /src/cinder-understack


RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      --upgrade \
      --no-sources \
      --constraint /upper-constraints.txt \
        /src/cinder \
        /src/cinder-understack

FROM quay.io/airshipit/cinder:2026.1-ubuntu_noble@sha256:008679877d3ab53f255400dead2943f63e235ee2bb390e4588430cd767f88449 AS final

RUN rm -rf /var/lib/openstack
COPY --from=build --link /var/lib/openstack /var/lib/openstack
