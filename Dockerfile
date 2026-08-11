FROM python:3.12-alpine

RUN apk add --no-cache curl yt-dlp \
    && addgroup -S app \
    && adduser -S -G app app
WORKDIR /app
COPY app /app/app
COPY run.py /app/run.py
RUN chown -R app:app /app
USER app
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD wget -q -O - http://127.0.0.1:8080/health >/dev/null || exit 1
CMD ["python", "/app/run.py"]
