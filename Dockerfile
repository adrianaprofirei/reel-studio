FROM python:3.12-slim

# ffmpeg brings libass (the `subtitles` filter); fontconfig is how libass finds
# the font by family name rather than by path.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        fontconfig \
    && rm -rf /var/lib/apt/lists/*

# Static ExtraBold face, not the Google variable font. libass renders a
# variable font at its default instance (wght=400), which would silently give
# us Regular weight instead of ExtraBold.
COPY fonts/Montserrat-ExtraBold.ttf /usr/share/fonts/truetype/montserrat/
RUN fc-cache -f > /dev/null \
    && fc-list : family style | grep -i montserrat

RUN pip install --no-cache-dir \
        fastapi==0.115.6 \
        "uvicorn[standard]==0.34.0" \
        python-multipart==0.0.20 \
        httpx==0.28.1 \
        cryptography==44.0.0 \
        google-auth==2.37.0 \
        requests==2.32.3 \
        pillow==11.1.0

WORKDIR /app
COPY app/ /app/

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    FONTS_DIR=/usr/share/fonts/truetype/montserrat

EXPOSE 8080

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
