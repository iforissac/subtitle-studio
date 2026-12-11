# Stage 1: Build whisper.cpp CLI (CPU)
FROM debian:bookworm-slim AS whisper-builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    git cmake build-essential ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 https://github.com/ggml-org/whisper.cpp.git /src/whisper.cpp \
    && cmake -B /src/whisper.cpp/build -S /src/whisper.cpp -DBUILD_SHARED_LIBS=OFF -DWHISPER_BUILD_EXAMPLES=ON -DWHISPER_BUILD_TESTS=OFF \
    && cmake --build /src/whisper.cpp/build --target whisper-cli -j$(nproc)

# Stage 2: Runtime image for Hugging Face Spaces (Docker SDK, port 7860)
FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg opencc libopencc-data \
    fonts-noto-cjk fonts-dejavu-core fontconfig \
    curl ca-certificates \
    && fc-cache -fv \
    && rm -rf /var/lib/apt/lists/*

# Non-root user required by Hugging Face Spaces
RUN useradd -m -u 1000 user
WORKDIR /app

COPY --from=whisper-builder /src/whisper.cpp/build/bin/whisper-cli /usr/local/bin/whisper-cli

# Download Whisper large-v3-turbo-q5_0 model into image
RUN mkdir -p /app/models /app/jobs \
    && curl -fL --retry 3 -o /app/models/ggml-large-v3-turbo-q5_0.bin \
       https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin

COPY pipeline.py server.py ./
COPY static/ ./static/

RUN chown -R user:user /app
USER user

ENV PORT=7860 \
    ENGINE_LABEL=cloud \
    WHISPER_BIN=/usr/local/bin/whisper-cli \
    WHISPER_MODEL=/app/models/ggml-large-v3-turbo-q5_0.bin \
    PYTHONUNBUFFERED=1

EXPOSE 7860

CMD ["python3", "server.py"]
