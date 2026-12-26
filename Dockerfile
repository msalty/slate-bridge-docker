# Slate Bridge in one container: the Swift engine that writes the vault, and
# the Python that reads accounts, keeps time and serves the admin page.
#
#   docker build -t slate-bridge .

FROM swift:6.2-bookworm AS engine
WORKDIR /src
COPY engine/Package.swift engine/Package.resolved ./
RUN swift package resolve
COPY engine/ ./
# The engine's own tests, the example vault byte for byte among them.
RUN swift test
RUN swift build -c release --static-swift-stdlib --product slate-bridge-engine \
 && install -D -s "$(swift build -c release --static-swift-stdlib --show-bin-path)/slate-bridge-engine" /out/slate-bridge-engine

FROM python:3.13-slim-bookworm
# The engine reads time zones from the system, the connectors from tzdata.
RUN apt-get update && apt-get install -y --no-install-recommends tzdata libstdc++6 && rm -rf /var/lib/apt/lists/*
COPY bridge/requirements.txt /tmp/
RUN pip install --no-cache-dir --root-user-action=ignore -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY --from=engine /out/slate-bridge-engine /usr/local/bin/
COPY bridge/slate_bridge /app/slate_bridge
RUN printf '#!/bin/sh\nexec python -m slate_bridge "$@"\n' > /usr/local/bin/slate-bridge \
 && chmod +x /usr/local/bin/slate-bridge && python -m compileall -q /app

ARG SLATE_BRIDGE_VERSION=dev
ENV SLATE_BRIDGE_VERSION=$SLATE_BRIDGE_VERSION PYTHONPATH=/app PYTHONUNBUFFERED=1 PUID=1000 PGID=1000
WORKDIR /app
# /vault is not declared, so that one nobody mounted is noticed.
VOLUME ["/state"]
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s CMD ["slate-bridge", "health"]
ENTRYPOINT ["slate-bridge"]
CMD ["serve"]
