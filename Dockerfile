FROM python:3.12-slim

# tzdata so timers and sunset follow TZ (e.g. -e TZ=America/New_York)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates openssh-client tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 1000 --create-home lights \
    && mkdir /data && chown lights:lights /data

WORKDIR /app
COPY --chown=lights:lights . .

# The image is updated by pulling a new tag, not by the in-app updater
ARG GOVEE_VERSION=development
RUN echo "$GOVEE_VERSION" > .version

ENV PORT=8765 \
    GOVEE_STATE=/data/state.json \
    PYTHONUNBUFFERED=1

USER lights
VOLUME /data
EXPOSE 8765

# Needs --network host: lights are found by UDP multicast on the LAN (ports 4001-4003)
CMD ["python", "server.py"]
