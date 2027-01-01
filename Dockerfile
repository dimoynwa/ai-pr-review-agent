# One image for the API and the worker (FR-25, FR-36). Dependencies come from
# uv.lock only (`uv sync --locked`), so Grode is the commit locked there; no
# separate install step. Grode's repository is public: no build secret, and no
# token is ever passed to the build (AC-36). Settings come from the environment
# at run time (docker-compose.yml, env_file .env); .env is not in the image.
#
#   docker compose up -d --build            # api + worker, see docker-compose.yml
#   docker compose exec worker uv run python -m app.codegraph version
FROM python:3.14-slim

# git: uv clones Grode, a git dependency.
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9.0 /uv /usr/local/bin/uv

# UV_NO_SYNC: `uv run` in the container uses the built .venv as it is.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_NO_SYNC=1 \
    PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
WORKDIR /app

# Dependencies first: this layer is rebuilt only when the lock changes.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY app ./app

EXPOSE 8000
CMD ["fastapi", "run", "app/api.py", "--host", "0.0.0.0", "--port", "8000"]
