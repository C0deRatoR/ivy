FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY homebot ./homebot

# ssh: server commands run on the host through it (SERVER_COMMANDS_USER).
# pacat: the speaker channel's microphone and speaker, through the host's PipeWire.
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client pulseaudio-utils && rm -rf /var/lib/apt/lists/*

# /data is created here so the named volume inherits the non-root owner.
RUN useradd --create-home app && mkdir /data && chown app /data
USER app
ENV PATH="/app/.venv/bin:$PATH" DB_PATH=/data/homebot.db
CMD ["python", "-m", "homebot"]
