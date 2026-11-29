ARG BUILD_FROM
FROM $BUILD_FROM

SHELL ["/bin/ash", "-o", "pipefail", "-c"]

# paho-mqtt is optional: the refresher only publishes to MQTT when a broker
# is configured, and it is skipped with a warning when the module is absent.
RUN apk add --no-cache python3 py3-pip ffmpeg \
 && pip3 install --no-cache-dir --break-system-packages paho-mqtt

COPY scripts/refresh_resolved.py /opt/xiaomi-go2rtc-offline/refresh_resolved.py
COPY wizard/setup.py /opt/xiaomi-go2rtc-offline/setup.py
COPY ha-addon/run.sh /run.sh

RUN chmod +x /run.sh /opt/xiaomi-go2rtc-offline/*.py

CMD ["/run.sh"]
