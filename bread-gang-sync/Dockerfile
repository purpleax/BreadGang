FROM mcr.microsoft.com/playwright/python:v1.64.1-noble

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# ffmpeg joins the separate video and audio streams YouTube serves.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY sync.py app.py entrypoint.sh ./
COPY static ./static
RUN chmod +x /app/entrypoint.sh

EXPOSE 8080
VOLUME ["/media", "/state"]
ENTRYPOINT ["/app/entrypoint.sh"]
