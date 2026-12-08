FROM python:3.13.18-slim-bookworm@sha256:281d39ff02e3b389401586134ff9e6572954687822a58055ec07a60ded4e0b7f

ARG AGY_SHA256
ARG AGY_VERSION

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates dbus gnome-keyring \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10002 worker \
    && useradd --uid 10002 --gid 10002 --create-home --shell /usr/sbin/nologin worker \
    && install -d -m 0755 /opt/agy /opt/challenge \
    && install -d -m 0700 -o worker -g worker /workspace

COPY --from=worker_cli --chmod=0555 /agy /opt/agy/agy
RUN test "${#AGY_SHA256}" -eq 64 \
    && printf '%s  %s\n' "$AGY_SHA256" /opt/agy/agy | sha256sum --strict --check -

COPY src/challenge_lab /opt/challenge/challenge_lab
ENV HOME=/home/worker PYTHONPATH=/opt/challenge PYTHONDONTWRITEBYTECODE=1
USER worker
WORKDIR /workspace

RUN --network=none python -m challenge_lab.provider_worker verify-binary \
    --workspace /workspace --version "$AGY_VERSION"

ENTRYPOINT ["python", "-m", "challenge_lab.provider_worker"]
CMD ["--help"]
