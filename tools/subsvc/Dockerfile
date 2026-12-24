FROM mwader/static-ffmpeg:7.1 AS ff
FROM python:3.12-slim
COPY --from=ff /ffmpeg /ffprobe /usr/local/bin/
COPY subsvc.py /app/subsvc.py
ENV PYTHONUNBUFFERED=1
CMD ["python3", "/app/subsvc.py"]
