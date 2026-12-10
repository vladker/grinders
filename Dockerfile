# канбан-бот: один процесс, одна база, входящие порты не нужны
FROM python:3.12-slim

# DejaVu - чтобы /pic рисовал кириллицу; tzdata - для TGKANBAN_TZ
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    TGKANBAN_DB=/data/tgkanban.db \
    TGKANBAN_BACKUP_DIR=/data/backups \
    TGKANBAN_PIC_DIR=/data/pic

WORKDIR /srv/tgkanban
COPY pyproject.toml README.md ./
COPY tgkanban ./tgkanban
RUN pip install --no-cache-dir --upgrade pip uv \
    && uv pip install --system .

VOLUME /data
CMD ["python", "-m", "tgkanban", "run"]
