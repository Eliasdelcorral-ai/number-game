# For any host that runs containers (Fly.io, Railway, a VPS...). Run ONE process: live data and
# the pick-locking scheduler live in memory. Mount a volume at /app/data to keep picks and the record.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
ENV PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT}"]
