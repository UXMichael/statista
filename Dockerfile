FROM python:3.13-slim
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir uv
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra storage --extra ui --extra silver --extra geo --extra energie --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --extra storage --extra ui --extra silver --extra geo --extra energie
ENTRYPOINT ["uv", "run", "--no-sync", "statista"]
