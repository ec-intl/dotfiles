FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# 1. Install the tools used by the shell, signing and Git fixtures.
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash git make openssh-client zsh && rm -rf /var/lib/apt/lists/*

# 2. Prepare the installer's wheels while the build still has network access.
COPY src/bash/requirements.txt /tmp/requirements.txt
RUN python -m pip download --no-cache-dir --only-binary=:all: \
    --dest /wheels --requirement /tmp/requirements.txt
ENV PIP_FIND_LINKS=/wheels PIP_NO_INDEX=1 PYTHONDONTWRITEBYTECODE=1
