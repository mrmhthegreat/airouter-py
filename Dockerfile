# airouter-py server image.
#   docker build -t airouter-py .
#   docker run -p 8080:8080 -v "$(pwd)/data:/data" -e AIROUTER_SECRET="$(openssl rand -hex 32)" airouter-py
# poppler-utils reads unusual PDFs better than the bundled reader; ffmpeg converts audio to mp3/opus.
# Both are optional: remove them below for a smaller image. Add tesseract-ocr to read scanned PDFs.
FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY airouter ./airouter
RUN pip install --no-cache-dir build && python -m build --wheel --outdir /wheels

FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends poppler-utils ffmpeg \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir "$(ls /wheels/*.whl)[server]" && rm -rf /wheels
RUN useradd --create-home --uid 10001 airouter && mkdir /data && chown airouter /data
USER airouter
ENV AIROUTER_DB=/data/airouter.db \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8080/healthz', timeout=4).status == 200 else 1)"
# AIROUTER_SECRET (encrypts provider keys) is required; AIROUTER_ADMIN_TOKEN enables the admin API.
CMD ["airouter", "serve", "-addr", ":8080"]
