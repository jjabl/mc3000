# MC3000 web app, talking to the charger over USB.
FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir "aiohttp>=3.9"
COPY mc3000 ./mc3000
ENV PYTHONUNBUFFERED=1
EXPOSE 8300
CMD ["python", "-m", "mc3000.app", "--usb", "--host", "0.0.0.0", "--port", "8300", "--db", "/data/mc3000.db"]
