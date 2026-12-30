FROM ghcr.io/prefix-dev/pixi:0.87.0@sha256:956c5b3640095935cec2f98e61decd53d2609dadda284e02b8d298e4ab53d4ab AS build
WORKDIR /opt/knarr
COPY pixi.toml pixi.lock ./
RUN pixi install --locked -e default -e runtime
ADD --checksum=sha256:5a28b1cca082d3b023ec0f5df9d9f9d52557036c6f2a21c1ffa11b93a984dd42 https://github.com/erlang/rebar3/releases/download/3.28.0/rebar3 /opt/knarr/.tools/bin/rebar3
RUN chmod 0755 .tools/bin/rebar3
ENV PATH="/opt/knarr/.pixi/envs/default/bin:/opt/knarr/.tools/bin:${PATH}"
COPY gleam.toml manifest.toml ./
RUN gleam deps download
COPY src src
RUN gleam export erlang-shipment \
    && erl -noshell -eval 'io:put_chars(erlang:system_info(otp_release)), halt().' > /opt/build-otp
# conda-forge's perl 5.32.1 is in the runtime environment only as erlang's
# dependency, and nothing the image runs uses it. Its fixable CVEs go with it
# (ticket 45); just image-check reruns Decision 0003's TLS check in the pruned
# image. Ubuntu's own perl-base stays.
COPY scripts/prune_runtime.py scripts/
RUN .pixi/envs/default/bin/python -I scripts/prune_runtime.py .pixi/envs/runtime perl

FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS runtime
WORKDIR /opt/knarr
COPY --from=build /opt/knarr/.pixi/envs/runtime /opt/knarr/.pixi/envs/runtime
COPY --from=build /opt/knarr/build/erlang-shipment /opt/knarr/shipment
COPY --from=build /opt/build-otp /opt/build-otp
COPY --chmod=0755 scripts/container-entrypoint.sh /opt/knarr/container-entrypoint.sh
ENV PATH="/opt/knarr/.pixi/envs/runtime/bin:${PATH}" \
    ERL_CRASH_DUMP=/tmp/erl_crash.dump
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["/opt/knarr/container-entrypoint.sh", "/opt/knarr/shipment/entrypoint.sh"]
CMD ["run"]
