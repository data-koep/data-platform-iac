FROM python:3.14-slim@sha256:080b4f1282edb604b21e61dfca35d1d215ed6cd1c17de27ccfc34e6fadc4ee49

ARG SOURCE_SHA256=dev
LABEL org.homelab.inkasso.source_sha256="${SOURCE_SHA256}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --no-cache-dir "psycopg[binary]==3.3.9" \
    && groupadd --gid 1000 sim \
    && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin sim

COPY simulator/ /app/simulator/
COPY dq_check.py /app/dq_check.py
COPY sql/ /app/sql/

RUN chmod -R a+rX /app

USER 1000:1000

ENTRYPOINT ["python", "-m", "simulator"]
