# Receipts app for the office NAS (Container Station). Same image for the web app and the worker.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      imagemagick libheif1 libreoffice-writer-nogui fonts-dejavu-core tini \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY pyproject.toml README.md ./
COPY receipts ./receipts
RUN pip install --no-cache-dir .
USER app
ENV RECEIPTS_DATA=/data RECEIPTS_SETTINGS=/data/settings.json PYTHONUNBUFFERED=1 HOME=/home/app
ENTRYPOINT ["tini", "--"]
CMD ["uvicorn", "receipts.web.app:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*"]
