#!/usr/bin/env bash
# =============================================================================
# Lab 01 - Infraestructura básica de eventos
# =============================================================================
# Crea los recursos mínimos para probar el flujo de eventos de UrbanMove:
#   - Bucket S3 del Data Lake con prefijos raw/, trusted/ y curated/
#   - Bus EventBridge personalizado (urbanmove-bus)
#   - Regla que enruta los eventos con source "urbanmove.*" a una cola SQS
#   - Cola SQS con redrive policy hacia una DLQ (maxReceiveCount=3)
#   - Política de cola que solo permite sqs:SendMessage desde la regla
#
# Después publica un evento de prueba y simula un consumidor que falla
# (recibe sin borrar) para verificar que el mensaje acaba en la DLQ.
#
# Uso:
#   ./scripts/aws-lab/01-eventos-basicos.sh
#   BUCKET=urbanmove-datalake-xxxx ./scripts/aws-lab/01-eventos-basicos.sh
#
# Requisitos: AWS CLI v2 con credenciales válidas, python3.
# Idempotente: reutiliza los recursos que ya existan.
# Limpieza: ./scripts/aws-lab/01-limpieza.sh
# =============================================================================
set -euo pipefail

export AWS_REGION="${AWS_REGION:-us-east-1}"
BUS="urbanmove-bus"
RULE="urbanmove-test-rule"
QUEUE="urbanmove-test-queue"
DLQ="urbanmove-test-dlq"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

paso() { printf '\n\033[1;34m== %s ==\033[0m\n' "$*"; }

# -----------------------------------------------------------------------------
paso "0. Comprobando credenciales"
aws sts get-caller-identity --query Arn --output text

# -----------------------------------------------------------------------------
paso "1. Bucket S3 del Data Lake"
# Los nombres de bucket son globales: se añade un sufijo aleatorio salvo que
# ya exista un bucket urbanmove-datalake-* o se pase BUCKET explícitamente.
if [[ -z "${BUCKET:-}" ]]; then
  BUCKET="$(aws s3api list-buckets --query "Buckets[?starts_with(Name,'urbanmove-datalake-')].Name | [0]" --output text)"
  if [[ "$BUCKET" == "None" || -z "$BUCKET" ]]; then
    BUCKET="urbanmove-datalake-$(head -c 3 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  fi
fi
if aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then
  echo "Bucket $BUCKET ya existe, se reutiliza"
else
  aws s3 mb "s3://$BUCKET"
fi
# S3 no tiene directorios; se crean objetos vacíos como marcadores de prefijo.
for zona in raw trusted curated; do
  aws s3api put-object --bucket "$BUCKET" --key "$zona/" >/dev/null
  echo "Prefijo $zona/ creado"
done

# -----------------------------------------------------------------------------
paso "2. Bus EventBridge"
if aws events describe-event-bus --name "$BUS" >/dev/null 2>&1; then
  echo "Bus $BUS ya existe"
else
  aws events create-event-bus --name "$BUS" --query EventBusArn --output text
fi

# -----------------------------------------------------------------------------
paso "3. DLQ y cola SQS"
# Retención de 14 días (máximo de SQS) en la DLQ para poder inspeccionar y
# reprocesar los mensajes fallidos.
DLQ_URL="$(aws sqs create-queue --queue-name "$DLQ" \
  --attributes MessageRetentionPeriod=1209600 --query QueueUrl --output text)"
DLQ_ARN="$(aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
  --attribute-names QueueArn --query Attributes.QueueArn --output text)"

# VisibilityTimeout bajo (5 s) solo para que la prueba de reintentos sea rápida.
# Tras 3 recepciones sin DeleteMessage, SQS mueve el mensaje a la DLQ.
cat > "$TMP/queue-attrs.json" <<EOF
{
  "VisibilityTimeout": "5",
  "RedrivePolicy": "{\"deadLetterTargetArn\":\"$DLQ_ARN\",\"maxReceiveCount\":\"3\"}"
}
EOF
Q_URL="$(aws sqs create-queue --queue-name "$QUEUE" \
  --attributes "file://$TMP/queue-attrs.json" --query QueueUrl --output text)"
Q_ARN="$(aws sqs get-queue-attributes --queue-url "$Q_URL" \
  --attribute-names QueueArn --query Attributes.QueueArn --output text)"
echo "Cola: $QUEUE  ->  DLQ: $DLQ"

# -----------------------------------------------------------------------------
paso "4. Regla EventBridge"
RULE_ARN="$(aws events put-rule --name "$RULE" --event-bus-name "$BUS" \
  --event-pattern '{"source":[{"prefix":"urbanmove."}]}' --query RuleArn --output text)"
echo "Regla: $RULE"

# -----------------------------------------------------------------------------
paso "5. Política de la cola y destino de la regla"
# Mínimo privilegio: solo el servicio EventBridge, solo desde esta regla y
# solo la acción SendMessage.
python3 - "$Q_ARN" "$RULE_ARN" > "$TMP/policy-attr.json" <<'PY'
import json, sys
queue_arn, rule_arn = sys.argv[1:]
policy = {
    "Version": "2012-10-17",
    "Statement": [{
        "Sid": "AllowEventBridge",
        "Effect": "Allow",
        "Principal": {"Service": "events.amazonaws.com"},
        "Action": "sqs:SendMessage",
        "Resource": queue_arn,
        "Condition": {"ArnEquals": {"aws:SourceArn": rule_arn}},
    }],
}
print(json.dumps({"Policy": json.dumps(policy)}))
PY
aws sqs set-queue-attributes --queue-url "$Q_URL" --attributes "file://$TMP/policy-attr.json"
aws events put-targets --event-bus-name "$BUS" --rule "$RULE" \
  --targets "Id=test-queue,Arn=$Q_ARN" --query FailedEntryCount --output text \
  | xargs -I{} echo "Destinos fallidos: {}"

# -----------------------------------------------------------------------------
paso "6. Publicación de evento de prueba (VehicleReserved)"
# Envelope común de eventos: event_id, event_type, schema_version, timestamp,
# source y correlation_id, con el payload específico en "data".
python3 - "$BUS" > "$TMP/event.json" <<'PY'
import json, sys, uuid, datetime
detail = {
    "event_id": str(uuid.uuid4()),
    "event_type": "VehicleReserved",
    "schema_version": "1.0",
    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "source": "urbanmove.reservations",
    "correlation_id": str(uuid.uuid4()),
    "data": {"reservation_id": "res-001", "vehicle_id": "bike-042",
             "user_id": "user-007", "zone_id": "zona-centro"},
}
print(json.dumps([{"EventBusName": sys.argv[1], "Source": detail["source"],
                   "DetailType": detail["event_type"], "Detail": json.dumps(detail)}]))
PY
aws events put-events --entries "file://$TMP/event.json" --query FailedEntryCount --output text \
  | xargs -I{} echo "Eventos fallidos al publicar: {}"

# -----------------------------------------------------------------------------
paso "7. Simulación de consumidor fallido -> DLQ"
# Se recibe el mensaje sin borrarlo. Cuando expira el visibility timeout vuelve
# a la cola; en la 4.ª recepción ya ha sido movido a la DLQ.
for i in 1 2 3 4; do
  n="$(aws sqs receive-message --queue-url "$Q_URL" --wait-time-seconds 20 \
        --attribute-names ApproximateReceiveCount \
        --query 'Messages[0].Attributes.ApproximateReceiveCount' --output text)"
  echo "Recepción $i -> ApproximateReceiveCount: $n"
done

echo
echo "Mensajes en la DLQ:"
aws sqs receive-message --queue-url "$DLQ_URL" --wait-time-seconds 10 \
  --max-number-of-messages 10 --query 'Messages[].Body' --output json \
  | python3 -c '
import json, sys
for body in json.load(sys.stdin) or []:
    b = json.loads(body)
    print(" -", b["detail-type"], "| correlation_id:", b["detail"]["correlation_id"])
'

paso "Resumen"
echo "Bucket:  $BUCKET"
echo "Bus:     $BUS   Regla: $RULE"
echo "Colas:   $QUEUE -> $DLQ"
echo "Limpieza: ./scripts/aws-lab/01-limpieza.sh"
