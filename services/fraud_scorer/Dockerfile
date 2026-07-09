FROM --platform=linux/amd64 python:3.11-slim

WORKDIR /app

COPY app.py .

RUN pip install --no-cache-dir \
    fastapi==0.115.0 \
    uvicorn[standard]==0.32.0 \
    xgboost==2.1.1 \
    scikit-learn==1.5.2 \
    requests==2.32.3 \
    numpy==1.26.4

# Model is mounted at runtime from the Snowflake stage — not baked into the image.
# See spec.yaml for the volume mount configuration.
ENV MODEL_DIR=/mnt/model

EXPOSE 8080

# UVICORN_WORKERS is injected at deploy time from config.yaml → serving.uvicorn_workers
# OFS_TIMEOUT_S is injected from config.yaml → serving.ofs_timeout_s
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port 8080 --workers ${UVICORN_WORKERS:-2} --log-level warning"]
