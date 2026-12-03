# TARGET ("new laptop") fixture: the distro's openssh client + rsync + python + uv. The repo is mounted at
# run time; scripts/migration_matrix.sh runs tests/integration against the source container.
ARG BASE=debian:stable
FROM ${BASE}
ARG FAMILY=debian
COPY scripts/bootstrap /opt/bootstrap
RUN sh /opt/bootstrap/${FAMILY}.sh
