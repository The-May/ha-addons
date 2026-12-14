FROM python:3.12-slim-bookworm

ENV PORT=8099 DATA_DIR=/data INGRESS=1 DB_PATH=/homeassistant/ha-matter-inventory.db

RUN apt-get update \
 && apt-get install -y --no-install-recommends libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

CMD ["python", "-u", "app.py"]
