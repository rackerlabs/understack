# syntax=docker/dockerfile:1

FROM quay.io/airshipit/venv_builder:2026.2-ubuntu_resolute@sha256:7c84ca6c047264d41c62e7893c3b7b80e96df3e301f50c303fc706b05a8f4c8a AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d /uv /uvx /bin/

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        git \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# pbr versions the package from its git history; the commits are enough,
# so skip the trees and blobs (nova's full history is ~10x the size)
# renovate: name=openstack/ironic repo=https://github.com/rackerlabs/ironic.git branch=understack/2026.2
ARG IRONIC_GIT_REF=92c228dd439db107dc42c618b249a401c19a1b2a
ADD --keep-git-dir=true https://github.com/rackerlabs/ironic.git#${IRONIC_GIT_REF} /src/ironic
RUN git -C /src/ironic fetch --filter=tree:0 --unshallow --tags

# renovate: name=openstack/sushy repo=https://github.com/rackerlabs/sushy.git branch=understack/2026.2
ARG SUSHY_GIT_REF=3da92dc4026f2110377b83f4960140bf1abbd730
ADD --keep-git-dir=true https://github.com/openstack/sushy.git#${SUSHY_GIT_REF} /src/sushy
RUN git -C /src/sushy fetch --filter=tree:0 --unshallow --tags && \
    sed -i '/sushy==.*/d' /upper-constraints.txt

COPY python/ironic-understack /src/understack/ironic-understack

RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      --upgrade \
      --constraint /upper-constraints.txt \
        /src/ironic \
        /src/sushy \
        /src/understack/ironic-understack

# download and unpack novnc; bump NOVNC_SHA256 with NOVNC_VERSION
# renovate: datasource=github-tags depName=novnc/noVNC extractVersion=^v(?<version>.*)$
ARG NOVNC_VERSION=1.6.0
ARG NOVNC_SHA256=5066103959ef4e9b10f37e5a148627360dd8414e4cf8a7db92bdbd022e728aaa
ADD --checksum=sha256:${NOVNC_SHA256} https://github.com/novnc/noVNC/archive/refs/tags/v${NOVNC_VERSION}.tar.gz /tmp/novnc.tar.gz
RUN \
   export PFX=noVNC-${NOVNC_VERSION} && \
   rm -rf /usr/share/novnc/ && \
   mkdir -p /usr/share/novnc/ && \
   tar -C /usr/share/novnc/ --strip-components=1 -zxvf /tmp/novnc.tar.gz "$PFX/app" "$PFX/core" "$PFX/vendor" "$PFX/vnc.html"
COPY containers/ironic/ironic-console-pod.yaml.template /var/lib/openstack/lib/python3.14/site-packages/ironic/console/container/

# renovate: datasource=docker depName=ghcr.io/rackerlabs/understack/ironic-ipxe versioning=semver
FROM ghcr.io/rackerlabs/understack/ironic-ipxe:1.0.0 AS ipxe

FROM quay.io/airshipit/ironic:2026.2-ubuntu_resolute@sha256:a50b1a0b047a2802d1ccd51f1c720db5ff3069e642260984d77ef2f974a97f18 AS final

ENV PATH="/var/lib/openstack/bin:$PATH"

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        genisoimage \
        isolinux \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# the kubernetes console container provider runs kubectl
COPY --from=registry.k8s.io/kubectl:v1.35.9@sha256:436cbaa8a019152063d638f412cf9d73ec29e56061529d28cbc231c6ab1b37a4 /bin/kubectl /usr/local/bin/kubectl

COPY --from=build --link /var/lib/openstack /var/lib/openstack
COPY --from=build /usr/share/novnc /usr/share/novnc
COPY --from=ipxe /snponly.efi /usr/lib/ipxe/snponly.efi
