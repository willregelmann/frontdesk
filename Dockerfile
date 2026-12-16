FROM python:3.15-slim
COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
ENV PATH=/app/.venv/bin:$PATH
RUN uv sync --frozen --no-cache --no-editable
USER nobody
# The Starlette instrumentation takes these only from the environment. Health checks and the ASGI send and receive
# spans would drown the requests worth tracing.
ENV OTEL_PYTHON_STARLETTE_EXCLUDED_URLS="/health$" OTEL_PYTHON_ASGI_EXCLUDE_SPANS="send,receive"
CMD ["frontdesk"]
