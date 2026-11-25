FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY collector.py server.py ./
USER 65534:65534
CMD ["python", "-m", "uvicorn", "server:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8080", "--limit-concurrency", "16", "--no-proxy-headers"]
