FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml ./
COPY ble_scale ./ble_scale
RUN pip install --no-cache-dir . && mkdir /data && chown 1000:1000 /data
USER 1000:1000
VOLUME /data
EXPOSE 8099
ENV PYTHONUNBUFFERED=1
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8099/healthz', timeout=4)"]
ENTRYPOINT ["ble-scale", "-c", "/data/config.json"]
CMD ["serve", "--data", "/data"]
