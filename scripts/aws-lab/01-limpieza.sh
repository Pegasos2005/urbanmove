#!/usr/bin/env bash
# =============================================================================
# Lab 01 - Limpieza
# =============================================================================
# Elimina los recursos creados por 01-eventos-basicos.sh. Necesario antes de
# gestionar estos recursos con Terraform para evitar conflictos de nombres.
#
#   ./scripts/aws-lab/01-limpieza.sh                 # no borra el bucket
#   BORRAR_BUCKET=1 ./scripts/aws-lab/01-limpieza.sh # también vacía y borra el bucket
# =============================================================================
set -uo pipefail
export AWS_REGION="${AWS_REGION:-us-east-1}"

BUS="urbanmove-bus"
RULE="urbanmove-test-rule"

echo "Quitando destino y regla..."
aws events remove-targets --event-bus-name "$BUS" --rule "$RULE" --ids test-queue >/dev/null 2>&1
aws events delete-rule --event-bus-name "$BUS" --name "$RULE" 2>/dev/null

echo "Borrando colas..."
for q in urbanmove-test-queue urbanmove-test-dlq; do
  url="$(aws sqs get-queue-url --queue-name "$q" --query QueueUrl --output text 2>/dev/null)" \
    && aws sqs delete-queue --queue-url "$url" && echo " - $q borrada"
done

echo "Borrando bus..."
aws events delete-event-bus --name "$BUS" 2>/dev/null && echo " - $BUS borrado"

if [[ "${BORRAR_BUCKET:-0}" == "1" ]]; then
  for b in $(aws s3api list-buckets --query "Buckets[?starts_with(Name,'urbanmove-datalake-')].Name" --output text); do
    aws s3 rb "s3://$b" --force && echo " - bucket $b borrado"
  done
else
  echo "Bucket conservado (usa BORRAR_BUCKET=1 para borrarlo)."
fi
