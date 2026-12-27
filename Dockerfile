FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tini \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY podcast_automation ./podcast_automation
COPY worker.py ./
COPY worker-k3s/reader.css worker-k3s/reader.js ./worker-k3s/
RUN useradd --create-home --uid 10001 podcast && mkdir /data && chown podcast:podcast /data
USER 10001:10001
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "/app/worker.py"]
