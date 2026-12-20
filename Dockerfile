# SurAgil.pm en un contenedor (para Fly.io, Render u otro servicio con disco persistente)
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    RUMBO_DATA=/data \
    RUMBO_CONFIG=/data/config.json \
    HOST=0.0.0.0 \
    PORT=8080 \
    TRUST_PROXY=1
RUN useradd --system --home /app --shell /usr/sbin/nologin suragil
WORKDIR /app
COPY app/server.py /app/server.py
COPY app/static /app/static
COPY deploy/entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh && mkdir -p /data
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:%s/api/status'%os.environ.get('PORT','8080'),timeout=4)" || exit 1
ENTRYPOINT ["/entrypoint.sh"]
