# Imagen ligera de Python 3.13 para Home Assistant OS
FROM python:3.13-alpine

# Volcar los logs sin buffer a la pestana Registro del complemento
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencias minimas: ISAPI (aiohikvision) y cliente MQTT v2 (paho-mqtt)
RUN pip install --no-cache-dir "aiohikvision[isapi]==0.3.0b5" paho-mqtt==2.1.0

# Copiar el servicio principal
COPY bridge.py /app/bridge.py

CMD ["python3", "/app/bridge.py"]
