# syntax=docker/dockerfile:1

FROM quay.io/airshipit/neutron:2026.1-ubuntu_noble@sha256:bd3a78384cd198fcdba3ca9302acdd779717d46db1fb23c262970060386f73ea AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d /uv /uvx /bin/

# pbr versions the package from its git history; the commits are enough,
# so skip the trees and blobs (nova's full history is ~10x the size)
# renovate: name=openstack/neutron repo=https://github.com/rackerlabs/neutron.git branch=understack/2026.1
ARG NEUTRON_GIT_REF=1d4990c19378dd2218998a17c1d8937cfbc5110d
ADD --keep-git-dir=true https://github.com/rackerlabs/neutron.git#${NEUTRON_GIT_REF} /src/neutron
RUN git -C /src/neutron fetch --filter=tree:0 --unshallow --tags

# renovate: name=openstack/neutron-lib repo=https://github.com/rackerlabs/neutron-lib.git branch=understack/2026.1
ARG NEUTRON_LIB_GIT_REF=275d4c95657ed4c3028401b48c15204d8a965420
ADD --keep-git-dir=true https://github.com/rackerlabs/neutron-lib.git#${NEUTRON_LIB_GIT_REF} /src/neutron-lib
RUN git -C /src/neutron-lib fetch --filter=tree:0 --unshallow --tags

# renovate: name=openstack/networking-baremetal repo=https://github.com/openstack/networking-baremetal.git branch=stable/2026.1
ARG NETWORKING_BAREMETAL_GIT_REF=c476ca73e449cbc860f4b3cf515d4b010c116e82
ADD --keep-git-dir=true https://github.com/openstack/networking-baremetal.git#${NETWORKING_BAREMETAL_GIT_REF} /src/networking-baremetal
RUN git -C /src/networking-baremetal fetch --filter=tree:0 --unshallow --tags

COPY python/neutron-understack /src/neutron-understack

RUN sed -i '/^neutron-lib==.*/d' /upper-constraints.txt

# --no-sources ignores neutron-understack's [tool.uv.sources] (a dev/test-only
# pin of neutron/neutron-lib to the understack/2026.1 git forks). Here we install
# those forks explicitly from /src, so honoring the git sources would just create
# a conflicting-URL error for neutron-lib.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      --upgrade \
      --no-sources \
      --constraint /upper-constraints.txt \
        /src/neutron \
        /src/neutron-lib \
        /src/networking-baremetal \
        /src/neutron-understack

FROM quay.io/airshipit/neutron:2026.1-ubuntu_noble@sha256:bd3a78384cd198fcdba3ca9302acdd779717d46db1fb23c262970060386f73ea AS final

RUN rm -rf /var/lib/openstack
COPY --from=build --link /var/lib/openstack /var/lib/openstack
