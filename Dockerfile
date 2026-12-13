FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    TZ=Europe/Stockholm \
    BF_NOTIFY_STATE_DIR=/state \
    BF_NOTIFY_INTERVAL_MINUTES=60
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY run.py config.json ./
USER 1000:1000
CMD ["python", "run.py"]
