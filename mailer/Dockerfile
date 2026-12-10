FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MAILER_DB=/data/mailer.db
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY mailer ./mailer
COPY static ./static
RUN mkdir -p /data && useradd -r -u 1000 app && chown app /data
USER app
VOLUME ["/data"]
EXPOSE 8025
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8025/manifest.webmanifest')"
CMD ["python", "-m", "mailer", "--host", "0.0.0.0", "--port", "8025"]
