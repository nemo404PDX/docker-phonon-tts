FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir aiohttp==3.14.5

WORKDIR /srv
COPY app/ /srv/app/
USER 10001:10001
ENV PYTHONUNBUFFERED=1
EXPOSE 8881
CMD ["python", "-m", "app.server"]
