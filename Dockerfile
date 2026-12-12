# virtudoc in an isolated container: the CLI, the stdio MCP server and the
# streamable HTTP server all run from this image; all state lives in /data.
#
#   docker build -t virtudoc .
#   docker run --rm -v virtudoc-data:/data virtudoc list
#   docker run -i --rm -v virtudoc-data:/data virtudoc serve      # MCP over stdio
#
# The container has no network access at runtime unless you grant it: indexing
# and search are offline, only `virtudoc fetch` needs the network.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIRTUDOC_HOME=/data \
    HOME=/home/virtudoc

# git backs `virtudoc fetch` for git URLs; everything else is pure Python.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY virtudoc ./virtudoc
RUN pip install . \
    && rm -rf /app

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin virtudoc \
    && install -d -o virtudoc -g virtudoc /data /work

USER virtudoc
WORKDIR /work
VOLUME ["/data"]
EXPOSE 8765

ENTRYPOINT ["virtudoc"]
CMD ["serve"]
