# syntax=docker/dockerfile:1

FROM quay.io/airshipit/nova:2026.1-ubuntu_noble@sha256:4ce9cda678afd0f8c7d107d19cb83c43b4d97e7c4e3c87f8c53177c296b4d8ae AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d /uv /uvx /bin/

# pbr versions the package from its git history; the commits are enough,
# so skip the trees and blobs (nova's full history is ~10x the size)
# renovate: name=openstack/nova repo=https://github.com/rackerlabs/nova.git branch=understack/2026.1
ARG NOVA_GIT_REF=2951670bf9f406d51e02a47c8c72be9e1c57633c
ADD --keep-git-dir=true https://github.com/rackerlabs/nova.git#${NOVA_GIT_REF} /src/nova
RUN git -C /src/nova fetch --filter=tree:0 --unshallow --tags

# The nova image doesn't keep the upper-constraints its venv was built with;
# take them from the matching venv_builder image.
COPY --from=quay.io/airshipit/venv_builder:2026.1-ubuntu_noble@sha256:d0b5d148c627943570a0662965bac8e4d29811d5417d263cb256b86c18e80260 /upper-constraints.txt /upper-constraints.txt
# The Ironic retry backport requires newer openstacksdk and keystoneauth1 releases.
RUN sed -i '/^openstacksdk==.*/d; /^keystoneauth1==.*/d' /upper-constraints.txt

RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      --upgrade \
      --constraint /upper-constraints.txt \
        /src/nova

FROM quay.io/airshipit/nova:2026.1-ubuntu_noble@sha256:4ce9cda678afd0f8c7d107d19cb83c43b4d97e7c4e3c87f8c53177c296b4d8ae AS final

RUN rm -rf /var/lib/openstack
COPY --from=build --link /var/lib/openstack /var/lib/openstack

# Copy ironic_understack into Nova virt drivers
# This copies the directory as-is; no explicit dependencies are installed.
# Dependencies (requests, oslo_config) are already provided by Nova's installation.
COPY python/nova-understack/ironic_understack /var/lib/openstack/lib/python3.12/site-packages/nova/virt/ironic_understack
