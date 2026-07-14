FROM --platform=linux/amd64 python:3.11-slim

WORKDIR /app

# Copy app and the EHI adapter (self-contained — no external package install needed)
COPY app.py thredd_ehi_adapter.py ./

RUN pip install --no-cache-dir \
    fastapi==0.115.0 \
    uvicorn[standard]==0.32.0 \
    requests==2.32.3 \
    numpy==1.26.4

# Required env vars: PATH_A_URL, PATH_B_URL, SNOWFLAKE_PAT
# Optional: ROUTE_TIMEOUT_S (default 5.0)

EXPOSE 8081

CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port 8081 --log-level warning"]
