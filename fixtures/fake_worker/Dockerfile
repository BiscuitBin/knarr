# The fake worker's image (ticket 29), built as the root Dockerfile builds
# knarr's: the locked pixi environments, the checksum-pinned rebar3, an
# erlang-shipment, and a non-root runtime on the same base. Build it from the
# repository root, so pixi.lock is the one owner of the OTP version:
#   docker build -f fixtures/fake_worker/Dockerfile .
# Dockerfile.dockerignore beside this file is its context allowlist.
FROM ghcr.io/prefix-dev/pixi:0.87.0@sha256:956c5b3640095935cec2f98e61decd53d2609dadda284e02b8d298e4ab53d4ab AS build
WORKDIR /opt/knarr
COPY pixi.toml pixi.lock ./
RUN pixi install --locked -e default -e runtime
ADD --checksum=sha256:5a28b1cca082d3b023ec0f5df9d9f9d52557036c6f2a21c1ffa11b93a984dd42 https://github.com/erlang/rebar3/releases/download/3.28.0/rebar3 /opt/knarr/.tools/bin/rebar3
RUN chmod 0755 .tools/bin/rebar3
ENV PATH="/opt/knarr/.pixi/envs/default/bin:/opt/knarr/.tools/bin:${PATH}"
WORKDIR /opt/knarr/fixtures/fake_worker
COPY fixtures/fake_worker/gleam.toml fixtures/fake_worker/manifest.toml ./
RUN gleam deps download
COPY fixtures/fake_worker/src src
RUN gleam export erlang-shipment \
    && erl -noshell -eval 'io:put_chars(erlang:system_info(otp_release)), halt().' > /opt/build-otp

FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS runtime
WORKDIR /opt/fake_worker
COPY --from=build /opt/knarr/.pixi/envs/runtime /opt/knarr/.pixi/envs/runtime
COPY --from=build /opt/knarr/fixtures/fake_worker/build/erlang-shipment /opt/fake_worker/shipment
COPY --from=build /opt/build-otp /opt/build-otp
COPY --chmod=0755 scripts/container-entrypoint.sh /opt/fake_worker/container-entrypoint.sh
ENV PATH="/opt/knarr/.pixi/envs/runtime/bin:${PATH}" \
    ERL_CRASH_DUMP=/tmp/erl_crash.dump
USER 10001:10001
EXPOSE 8080 8081
ENTRYPOINT ["/opt/fake_worker/container-entrypoint.sh", "/opt/fake_worker/shipment/entrypoint.sh"]
CMD ["run"]
