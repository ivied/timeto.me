FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
RUN useradd --system --uid 10001 timeto && mkdir /data && chown timeto /data
USER timeto
ENV TIMETO_DB_PATH=/data/timeto.db
EXPOSE 8080
# The port is published on 127.0.0.1 only, so whatever reaches it is the reverse proxy.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
