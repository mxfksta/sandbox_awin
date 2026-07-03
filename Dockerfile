FROM python:3.12-slim

WORKDIR /app

# Keep image lean and avoid writing .pyc / buffering logs.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY awin_mcp.py .

# Cloud Run sets $PORT at runtime; default to 8080 for local docker run.
ENV PORT=8080
EXPOSE 8080

# Run as a non-root user.
RUN useradd --create-home --shell /bin/bash appuser
USER appuser

CMD ["python", "awin_mcp.py"]
