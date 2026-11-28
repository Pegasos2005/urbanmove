"""Configuración común de pytest para todo el monorepo."""

import os

# Credenciales falsas: los tests nunca deben tocar AWS real.
os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
os.environ["AWS_ACCESS_KEY_ID"] = "test"
os.environ["AWS_SECRET_ACCESS_KEY"] = "test"
os.environ.pop("AWS_ENDPOINT_URL", None)
os.environ.pop("AWS_PROFILE", None)
os.environ["JWT_SECRET"] = "test-secret-con-longitud-suficiente-para-hs256"
os.environ["ENABLE_CONSUMER"] = "false"
