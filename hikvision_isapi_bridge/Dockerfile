# Imagen ligera de Python 3.12 para Home Assistant OS
FROM python:3.12-alpine

# Volcar los logs sin buffer a la pestana Registro del complemento
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencias minimas: HTTP Digest (requests) y cliente MQTT v2 (paho-mqtt)
RUN pip install --no-cache-dir requests==2.32.3 paho-mqtt==2.1.0

# Copiar el servicio principal
COPY bridge.py /app/bridge.py

CMD ["python3", "/app/bridge.py"]
