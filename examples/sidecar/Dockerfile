# syntax=docker/dockerfile:1
# The example sidecar: Python for the program, ffmpeg for the work. It isn't built on the helper's image and has none of its
# parts, so it needs a rebuild only for ffmpeg's own updates.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

COPY sidecar.py /app/sidecar.py

# The same user as the helper's: the folder they share belongs to it, and nobody else can open it.
USER 10001:10001
CMD ["python", "-u", "/app/sidecar.py"]
