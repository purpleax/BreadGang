FROM mcr.microsoft.com/playwright/python:v1.64.1-noble

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY sync.py app.py entrypoint.sh ./
COPY static ./static
RUN chmod +x /app/entrypoint.sh

EXPOSE 8080
VOLUME ["/media", "/state"]
ENTRYPOINT ["/app/entrypoint.sh"]
