# syntax=docker/dockerfile:1

FROM quay.io/airshipit/octavia:2026.1-ubuntu_noble@sha256:1f9d32458131faa749e4f20a1767a13ece09b60f976b55d7e409f4464942f9d4 AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d /uv /uvx /bin/

RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      --constraint /upper-constraints.txt \
        ovn-octavia-provider \
        ovsdbapp

FROM quay.io/airshipit/octavia:2026.1-ubuntu_noble@sha256:1f9d32458131faa749e4f20a1767a13ece09b60f976b55d7e409f4464942f9d4 AS final

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libunbound-dev \
        libunwind-dev \
        python3-unbound \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

COPY --from=build --link /var/lib/openstack /var/lib/openstack
