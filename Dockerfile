FROM python:3.12-slim

# ffmpeg brings libass (the `subtitles` filter); fontconfig is how libass finds
# the font by family name rather than by path.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        fontconfig \
    && rm -rf /var/lib/apt/lists/*

# The caption styles' fonts — static faces, not Google's variable fonts:
# libass renders a variable font at its default instance (wght=400), which
# would silently give Regular instead of the weight a style asks for. libass
# also swaps a family it cannot find for a fallback without an error, so the
# build stops here instead if any family workflow/ass-generator.js names is
# missing. See fonts/README.md.
COPY fonts/*.ttf /usr/share/fonts/truetype/captions/
RUN fc-cache -f > /dev/null \
    && for f in "Montserrat ExtraBold" "Montserrat Black" "Poppins SemiBold" \
                "Bebas Neue" "Bangers" "Playfair Display SemiBold" "Anton"; do \
         fc-list : family | tr ',' '\n' | grep -qx "$f" \
           || { echo "caption font missing: $f"; exit 1; }; \
       done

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
    FONTS_DIR=/usr/share/fonts/truetype/captions

EXPOSE 8080

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
