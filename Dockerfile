FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATABASE_NAME=/data/database.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY selling_bot.py .

RUN mkdir -p /data
#VOLUME ["/data"]

CMD ["python", "-u", "selling_bot.py"]
