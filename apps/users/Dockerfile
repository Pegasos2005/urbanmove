# Construir desde la raíz del repo:
#   docker build -f apps/users/Dockerfile -t urbanmove/app-users .
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY apps/users /src
RUN pip install /src \
    && cp -r /src/.streamlit /app/.streamlit \
    && cp -r /src/users_app /app/users_app \
    && rm -rf /src

RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8501
HEALTHCHECK --interval=15s --timeout=3s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8501/_stcore/health', timeout=2).status == 200 else 1)"

CMD ["streamlit", "run", "users_app/app.py", "--server.port=8501", "--server.address=0.0.0.0"]
