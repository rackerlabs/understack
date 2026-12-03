# syntax=docker/dockerfile:1
ARG OPENSTACK_VERSION="required_argument"
FROM quay.io/airshipit/horizon:${OPENSTACK_VERSION}-ubuntu_resolute AS build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
ARG OPENSTACK_VERSION="required_argument"
# Blazar (reservation) dashboard plugin
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      --constraint https://releases.openstack.org/constraints/upper/${OPENSTACK_VERSION} \
        blazar-dashboard
# Horizon discovers plugin panels from its local enabled directory
RUN cp /var/lib/openstack/lib/python3*/site-packages/blazar_dashboard/enabled/_*.py \
       /var/lib/openstack/lib/python3*/site-packages/openstack_dashboard/local/enabled/

ARG OPENSTACK_VERSION="required_argument"
FROM quay.io/airshipit/horizon:${OPENSTACK_VERSION}-ubuntu_resolute AS final
COPY --from=build --link /var/lib/openstack /var/lib/openstack
