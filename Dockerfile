FROM astral/uv:python3.12-bookworm-slim

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy
ENV PATH="/app/.venv/bin:$PATH"

# Layer-cache dependencies separately from source using uv.lock and a BuildKit
# cache mount so code/doc edits don't invalidate this layer and wheel downloads
# are reused across rebuilds without bloating the image.
COPY pyproject.toml uv.lock ./
ARG EXTRAS=""
RUN --mount=type=cache,target=/root/.cache/uv \
    EXTRA_FLAGS=""; \
    for e in $(echo "$EXTRAS" | tr ',' ' '); do EXTRA_FLAGS="$EXTRA_FLAGS --extra $e"; done; \
    uv sync --frozen --no-install-project --no-dev $EXTRA_FLAGS

# Copy only the minimal runtime files (docs/tests/config-for-dev stay out so
# editing them never invalidates the image layers).
COPY app.py models.py config.yaml ./
COPY engines ./engines
COPY frontend ./frontend
COPY pdf ./pdf
COPY playback ./playback
COPY text ./text
COPY utils ./utils
COPY docs/logo.svg ./docs/logo.svg

# 0.0.0.0 inside the container so `docker run -p` port-mapping can reach the
# server — README's "127.0.0.1, local-only" stance is about the host's own
# network interface, not this container-internal bind; docker still won't
# expose the port unless you publish it with -p/-e PORT.
ENV HOST=0.0.0.0
ENV PORT=3320
EXPOSE 3320

ENTRYPOINT ["/app/.venv/bin/python", "app.py"]
