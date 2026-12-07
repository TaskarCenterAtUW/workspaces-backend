FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Change the working directory to the `app` directory
WORKDIR /app

# @test: The environment is built into the image and used as is: UV_PROJECT_ENVIRONMENT is set before the first `uv sync`, and CMD runs `uv run --no-sync`, so starting a container installs nothing
# The environment the `uv sync` steps below build and CMD runs from. It has to
# be set before them: set after them, it pointed `uv run` at an environment
# that didn't exist yet, so every container start created it and downloaded
# all dependencies from PyPI. Named other than .venv so that a local .venv,
# copied in by `ADD . /app`, can't replace it.
ENV UV_PROJECT_ENVIRONMENT=.uvenv

# Install dependencies
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-install-project

# Copy the project into the image
ADD . /app

# Sync the project
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen

# The commit this image was built from, reported to Sentry as the release.
# Set by the deploy workflow; declared last so a new commit doesn't
# invalidate the dependency layers above.
ARG CODE_VERSION=unknown
ENV CODE_VERSION=$CODE_VERSION

# @test: uvicorn serves with httptools and uvloop (from uvicorn[standard]), which its default "auto" http and loop settings pick whenever they are installed
# @test: uvicorn runs without its access log, which repeats what App Service's HTTP logs (AppServiceHTTPLogs) record for every request
# Run with uvicorn. No access log: App Service already logs every request, with
# the real client IP (uvicorn sees only the front end's 169.254.x address).
CMD ["uv", "run", "--no-sync", "uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
