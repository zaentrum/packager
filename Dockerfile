# Base-image registry prefix. Empty default = public Docker Hub; a private
# deploy mirror passes --build-arg BASE=registry.example/library/ .
ARG BASE=
# Per-item CMAF packager. Slim image — no CUDA, no faster-whisper, no
# chromaprint. Just ffmpeg + shaka-packager + a small Python worker that
# claims items from katalog and runs the package.
#
# This used to live as a thread inside katalog-analyzer's main loop. The
# split lets a packager OOM or codec crash take down only this pod, lets
# us scale packager replicas independently (CPU-bound), and shaves the
# image from ~3 GB (CUDA base) to ~250 MB.
FROM ${BASE}python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# mkvtoolnix (mkvmerge, mkvextract): a VobSub track's .idx + .sub sidecar,
# which FFmpeg has no muxer for. curl + ca-certificates: fetch the ffmpeg
# and shaka-packager binaries at build time and validate TLS to katalog at
# runtime. xz-utils: unpack the ffmpeg archive.
RUN apt-get update && apt-get install -y --no-install-recommends \
      mkvtoolnix \
      ca-certificates \
      curl \
      xz-utils \
    && rm -rf /var/lib/apt/lists/* \
    && mkvextract --version

# ffmpeg / ffprobe: source-side transmux + per-stream probe + trickplay
# sprite generation. Not Debian's package, whose version moves with the base
# image's Debian release: the static build the transcoder's image installs,
# by its address and checksum (the release's checksums.sha256). The times the
# packager writes pictures with count in another unit from ffmpeg 8.1 on, so
# the build fails unless both are 7.1. The build needs nothing but glibc: no
# library or font of Debian's is installed for it.
# The URL points at a dated monthly archive, not `latest/`, which drops old
# release branches. It is for x86-64; a build for another architecture, or a
# mirror, passes --build-arg FFMPEG_BUILD_URL=... FFMPEG_SHA256=... (an empty
# FFMPEG_SHA256 skips the check).
ARG FFMPEG_BUILD_URL=https://github.com/BtbN/FFmpeg-Builds/releases/download/autobuild-2026-07-31-14-10/ffmpeg-n7.1.5-12-g1fdbca85aa-linux64-gpl-7.1.tar.xz
ARG FFMPEG_SHA256=c1e6caf48923dd8e6bc5e54d51ba70c321175b8162ae9c414c392990e72f0e79
RUN curl -fsSL "${FFMPEG_BUILD_URL}" -o /tmp/ffmpeg.tar.xz \
    && if [ -n "${FFMPEG_SHA256}" ]; then \
         echo "${FFMPEG_SHA256}  /tmp/ffmpeg.tar.xz" | sha256sum -c -; \
       fi \
    && mkdir -p /tmp/ffmpeg \
    && tar -xJf /tmp/ffmpeg.tar.xz -C /tmp/ffmpeg --strip-components=1 \
    && install -m 0755 /tmp/ffmpeg/bin/ffmpeg /usr/local/bin/ffmpeg \
    && install -m 0755 /tmp/ffmpeg/bin/ffprobe /usr/local/bin/ffprobe \
    && rm -rf /tmp/ffmpeg /tmp/ffmpeg.tar.xz \
    && for tool in ffmpeg ffprobe; do \
         "$tool" -version | head -n 1 | grep -E "^$tool version n?7\.1([. -]|$)" \
           || { echo "$tool is not 7.1" >&2; exit 1; }; \
         if [ -e "/usr/bin/$tool" ]; then echo "a second $tool is installed" >&2; exit 1; fi; \
       done

# shaka-packager: Google's CMAF/HLS/DASH packager. Pinned to the same
# version used historically by the analyzer pod so package layout
# remains identical across the cutover.
# The binary's sha256 is pinned with it (the release publishes none): a
# version bump changes both.
ARG SHAKA_PACKAGER_VERSION=v3.4.2
ARG SHAKA_PACKAGER_SHA256=7bdefe5a25fe84535c6c1a425f4c3c6b65fa85c441c2aeba01254b3c0f4b1956
RUN curl -fsSL -o /usr/local/bin/packager \
      "https://github.com/shaka-project/shaka-packager/releases/download/${SHAKA_PACKAGER_VERSION}/packager-linux-x64" \
    && echo "${SHAKA_PACKAGER_SHA256}  /usr/local/bin/packager" | sha256sum -c - \
    && chmod +x /usr/local/bin/packager \
    && /usr/local/bin/packager --version

WORKDIR /app

# Runtime deps first (cached separately from source). confluent-kafka's
# manylinux wheel bundles librdkafka, so this glibc base needs no extra
# apt packages for Kafka.
RUN pip install httpx==0.28.1 confluent-kafka==2.5.3 structlog==25.4.0 fastapi==0.118.0 "uvicorn[standard]==0.32.0"

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-deps -e .

# OpenShift runs containers under a random non-root uid that's in GID 0.
# Make everything group-writable so the runtime can own it.
RUN chown -R 0:0 /app && chmod -R g=u /app

# The image's version, its release tag or its commit (the image workflow's
# build-arg), which the packager names in its report of the rules it runs with.
ARG IMAGE_VERSION=
ENV IMAGE_VERSION=${IMAGE_VERSION}

EXPOSE 8080
CMD ["python", "-m", "packager.main"]
