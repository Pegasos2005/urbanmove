# Construir desde la raíz del repo:
#   docker build -f services/zones/Dockerfile -t urbanmove/zones .
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY libs/common /src/libs/common
COPY services/zones /src/services/zones
RUN pip install /src/libs/common /src/services/zones && rm -rf /src

RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health', timeout=2).status == 200 else 1)"

CMD ["uvicorn", "zones.main:app", "--host", "0.0.0.0", "--port", "8000"]
