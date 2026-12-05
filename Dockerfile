FROM python:3.14-slim
LABEL org.opencontainers.image.source="https://github.com/marcelloemme/gigio-ingest" \
      org.opencontainers.image.description="Copia verificata degli SSD di lavoro verso le share di Unraid" \
      org.opencontainers.image.licenses="NOASSERTION"
# l'estrazione dei .tzst usa compression.zstd della libreria standard: se manca, la costruzione si ferma qui
RUN python3 -c "import compression.zstd"
COPY app/ /app/
ENV SORGENTE=/ssd DESTINAZIONE=/server DATI=/data PORTA=8765 \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Europe/Rome
# nobody:users su Unraid: file e cartelle creati come il resto delle share
USER 99:100
EXPOSE 8765
CMD ["python3", "-u", "/app/server.py"]
