# SOURCE ("old laptop") fixture: sshd + rsync + a seeded home dir + that distro's own package database.
# Build from the repo root:  docker build -f docker/source/Dockerfile --build-arg BASE=debian:stable --build-arg FAMILY=debian .
ARG BASE=debian:stable
FROM ${BASE}
ARG FAMILY=debian
ARG SIMULATE=-
COPY scripts/bootstrap /opt/bootstrap
RUN SKIP_UV=1 sh /opt/bootstrap/${FAMILY}.sh
COPY docker/source/seed.sh docker/source/entrypoint.sh /opt/fixture/
RUN sh /opt/fixture/seed.sh "${FAMILY}" "${SIMULATE}"
ENTRYPOINT ["sh", "/opt/fixture/entrypoint.sh"]
