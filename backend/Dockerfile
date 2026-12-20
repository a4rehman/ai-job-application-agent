FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The headless browser is only needed for ATS form submission, which stays off
# unless AUTO_SUBMIT_ENABLED is set. Build with --build-arg INSTALL_BROWSER=1
# to include it (adds roughly 500 MB to the image).
ARG INSTALL_BROWSER=0
RUN if [ "$INSTALL_BROWSER" = "1" ]; then playwright install chromium --with-deps; fi

COPY . .

RUN useradd --create-home appuser && chown -R appuser /app
USER appuser

ENV PORT=8000
EXPOSE 8000

# Same image runs the API (default) and the hourly worker
# (start command: python -m app.workers.hourly_runner).
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]
