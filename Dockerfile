# TrailMice agent: local web app (review inbox, contact form, playground, metrics)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install dependencies first so code edits don't reinstall them
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install -e .

COPY data ./data
COPY prompts ./prompts
COPY evals ./evals
COPY scripts ./scripts

# Run as a normal user; var/ holds the SQLite database (mounted as a volume)
RUN useradd --create-home --uid 1000 app && mkdir -p /app/var && chown -R app /app/var
USER app

EXPOSE 8000
# 0.0.0.0 inside the container; compose publishes it on 127.0.0.1 only
CMD ["trailmice", "serve", "--host", "0.0.0.0", "--port", "8000"]
