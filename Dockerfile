FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN uv pip install --system --no-cache .
USER nobody
# The Starlette instrumentation takes these only from the environment. Health checks and the ASGI send and receive
# spans would drown the requests worth tracing.
ENV OTEL_PYTHON_STARLETTE_EXCLUDED_URLS="/health$" OTEL_PYTHON_ASGI_EXCLUDE_SPANS="send,receive"
CMD ["frontdesk"]
