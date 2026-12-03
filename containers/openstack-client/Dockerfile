# syntax=docker/dockerfile:1
ARG OPENSTACK_VERSION="required_argument"
FROM quay.io/airshipit/openstack-client:${OPENSTACK_VERSION}-ubuntu_resolute AS build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
ARG OPENSTACK_VERSION="required_argument"
# adds the `openstack reservation` commands (Blazar)
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      --constraint https://releases.openstack.org/constraints/upper/${OPENSTACK_VERSION} \
        python-blazarclient

ARG OPENSTACK_VERSION="required_argument"
FROM quay.io/airshipit/openstack-client:${OPENSTACK_VERSION}-ubuntu_resolute AS final
COPY --from=build --link /var/lib/openstack /var/lib/openstack
