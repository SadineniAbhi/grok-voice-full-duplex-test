FROM python:3.11-slim

# aiortc/PyAV usually ship manylinux wheels with ffmpeg bundled, but we keep
# the dev headers + ffmpeg around as a fallback in case pip has to build
# from source on your target arch.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        pkg-config \
        ffmpeg \
        libavdevice-dev \
        libavfilter-dev \
        libavformat-dev \
        libavcodec-dev \
        libswresample-dev \
        libswscale-dev \
        libavutil-dev \
        libopus-dev \
        libvpx-dev \
        libsrtp2-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PORT=8000
EXPOSE 8000

# Respect $PORT so this also runs as-is on platforms like Railway that
# assign their own port and expect the app to bind to it.
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
