FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    DATA_DIR=/data PERSON_MODEL=/models/yolox_s.onnx TZ=Europe/Prague

RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core tzdata curl \
 && rm -rf /var/lib/apt/lists/*

# detektor osob pro GDPR anonymizaci (YOLOX-S, Apache 2.0)
RUN mkdir -p /models \
 && curl -fsSL -o /models/yolox_s.onnx \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD curl -fs http://localhost:8080/health || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log"]
