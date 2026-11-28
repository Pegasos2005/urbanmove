#!/usr/bin/env bash
# Empaqueta una Lambda en build/lambdas/<nombre>.zip listo para AWS Lambda (python3.13, x86_64).
#
#   ./scripts/package_lambda.sh datalake-ingest
#   ./scripts/package_lambda.sh --all
#
# Contenido del zip:
#   - Dependencias de terceros resueltas desde uv.lock, compiladas para manylinux x86_64
#     (independiente del sistema donde se ejecute el script).
#   - urbanmove_common (libs/common) y el paquete de la Lambda, copiados como código fuente.
# Se excluye boto3/botocore porque ya los incluye el runtime de Lambda.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/build/lambdas"
EXCLUDE='^(boto3|botocore|s3transfer|jmespath|python-dateutil|six|urllib3)=='

package() {
  local name="$1"
  local src="$ROOT/lambdas/$name"
  local module="${name//-/_}"
  [[ -d "$src/$module" ]] || { echo "No existe lambdas/$name/$module" >&2; exit 1; }

  local work="$OUT/$name"
  rm -rf "$work" "$OUT/$name.zip"
  mkdir -p "$work"

  # Dependencias de terceros fijadas en uv.lock (sin paquetes del workspace).
  (cd "$ROOT" && uv export --frozen --package "$name" --no-dev --no-emit-workspace \
      --no-hashes --no-header --no-annotate) \
    | grep -Ev "$EXCLUDE" | grep -Ev '^\s*(#|$)' > "$work/requirements.txt" || true

  if [[ -s "$work/requirements.txt" ]]; then
    uv pip install --quiet --target "$work" --requirement "$work/requirements.txt" \
      --python-platform x86_64-manylinux2014 --python-version 3.13 --only-binary :all:
  fi
  rm -f "$work/requirements.txt"

  cp -r "$ROOT/libs/common/urbanmove_common" "$work/"
  cp -r "$src/$module" "$work/"
  rm -rf "$work/bin" "$work/.lock"
  find "$work" \( -name "__pycache__" -o -name "*.dist-info" -o -name "tests" \) -prune -exec rm -rf {} +

  (cd "$work" && zip -qr9 "$OUT/$name.zip" .)
  rm -rf "$work"
  echo "$OUT/$name.zip ($(du -h "$OUT/$name.zip" | cut -f1)) handler=$module.handler.handler"
}

if [[ "${1:-}" == "--all" ]]; then
  for dir in "$ROOT"/lambdas/*/; do package "$(basename "$dir")"; done
elif [[ -n "${1:-}" ]]; then
  package "$1"
else
  echo "Uso: $0 <nombre-lambda> | --all" >&2
  exit 1
fi
