#!/usr/bin/env bash
# Inicialización de LocalStack: se ejecuta automáticamente cuando LocalStack está listo
# (montado en /etc/localstack/init/ready.d). Es idempotente.
#
# Crea el equivalente local de la infraestructura AWS:
#   - Data Lake (S3) con zonas raw/trusted/curated
#   - Bus de eventos urbanmove-bus
#   - Tablas DynamoDB (una por servicio)
#   - Una cola SQS + DLQ + regla EventBridge por consumidor (docs/events/catalogo.md)
#   - Datos semilla
set -euo pipefail

REGION="us-east-1"
ACCOUNT="000000000000"
BUCKET="urbanmove-datalake-local"
BUS="urbanmove-bus"
log() { echo "[bootstrap] $*"; }

# ----------------------------------------------------------------------------- S3
log "Data Lake: s3://$BUCKET"
awslocal s3 mb "s3://$BUCKET" >/dev/null 2>&1 || true
for zona in raw trusted curated; do
  awslocal s3api put-object --bucket "$BUCKET" --key "$zona/" >/dev/null
done

# ----------------------------------------------------------------------------- Bus
log "Bus de eventos: $BUS"
awslocal events describe-event-bus --name "$BUS" >/dev/null 2>&1 \
  || awslocal events create-event-bus --name "$BUS" >/dev/null

# ----------------------------------------------------------------------------- DynamoDB
# table <nombre> <hash> [range] [gsi_nombre gsi_hash gsi_range]
table() {
  local name="$1" hash="$2" range="${3:-}" gsi="${4:-}" gsi_hash="${5:-}" gsi_range="${6:-}"
  if awslocal dynamodb describe-table --table-name "$name" >/dev/null 2>&1; then
    log "Tabla $name ya existe"; return
  fi
  local attrs="AttributeName=$hash,AttributeType=S"
  local keys="AttributeName=$hash,KeyType=HASH"
  [[ -n "$range" ]] && attrs+=" AttributeName=$range,AttributeType=S" && keys+=" AttributeName=$range,KeyType=RANGE"
  local extra=()
  if [[ -n "$gsi" ]]; then
    [[ "$gsi_hash" != "$hash" && "$gsi_hash" != "$range" ]] && attrs+=" AttributeName=$gsi_hash,AttributeType=S"
    [[ "$gsi_range" != "$hash" && "$gsi_range" != "$range" ]] && attrs+=" AttributeName=$gsi_range,AttributeType=S"
    extra=(--global-secondary-indexes "[{\"IndexName\":\"$gsi\",\"KeySchema\":[{\"AttributeName\":\"$gsi_hash\",\"KeyType\":\"HASH\"},{\"AttributeName\":\"$gsi_range\",\"KeyType\":\"RANGE\"}],\"Projection\":{\"ProjectionType\":\"ALL\"}}]")
  fi
  # shellcheck disable=SC2086
  awslocal dynamodb create-table --table-name "$name" --billing-mode PAY_PER_REQUEST \
    --attribute-definitions $attrs --key-schema $keys "${extra[@]}" >/dev/null
  log "Tabla $name creada"
}

table urbanmove-zones        zone_id
table urbanmove-identity     pk
table urbanmove-profiles     user_id
table urbanmove-reservations reservation_id "" user-index        user_id        created_at
table urbanmove-rides        ride_id        "" user-index        user_id        started_at
table urbanmove-history      entity_key     sk correlation-index correlation_id sk
table urbanmove-inventory    vehicle_id
table urbanmove-availability vehicle_id     "" zone-index        zone_id        status
table urbanmove-telemetry    vehicle_id
table urbanmove-incidents    incident_id    "" vehicle-index     vehicle_id     created_at
table urbanmove-telemetry-processed event_id
table urbanmove-maintenance  order_id       "" vehicle-index     vehicle_id     created_at
table urbanmove-relocation   order_id

# Las marcas de eventos procesados caducan solas (ProcessedEvents.TTL_SECONDS).
awslocal dynamodb update-time-to-live --table-name urbanmove-telemetry-processed   --time-to-live-specification Enabled=true,AttributeName=expires_at >/dev/null 2>&1 || true

# ----------------------------------------------------------------------------- Consumidores
# consumer <cola> <patrón-json> [delay_segundos]
consumer() {
  local name="$1" pattern="$2" delay="${3:-0}"
  local dlq_url dlq_arn q_arn
  dlq_url=$(awslocal sqs create-queue --queue-name "$name-dlq" \
    --attributes MessageRetentionPeriod=1209600 --query QueueUrl --output text)
  dlq_arn=$(awslocal sqs get-queue-attributes --queue-url "$dlq_url" \
    --attribute-names QueueArn --query Attributes.QueueArn --output text)
  awslocal sqs create-queue --queue-name "$name" --attributes "{
    \"VisibilityTimeout\": \"30\",
    \"DelaySeconds\": \"$delay\",
    \"RedrivePolicy\": \"{\\\"deadLetterTargetArn\\\":\\\"$dlq_arn\\\",\\\"maxReceiveCount\\\":\\\"5\\\"}\"
  }" >/dev/null
  q_arn="arn:aws:sqs:$REGION:$ACCOUNT:$name"
  awslocal events put-rule --name "$name" --event-bus-name "$BUS" --event-pattern "$pattern" >/dev/null
  awslocal events put-targets --event-bus-name "$BUS" --rule "$name" \
    --targets "Id=$name,Arn=$q_arn" >/dev/null
  log "Consumidor $name (+ DLQ) conectado al bus"
}

types() {  # types A B C -> {"source":[{"prefix":"urbanmove."}],"detail-type":["A","B","C"]}
  local list; list=$(printf '"%s",' "$@"); list="[${list%,}]"
  echo "{\"source\":[{\"prefix\":\"urbanmove.\"}],\"detail-type\":$list}"
}

consumer profiles-events     "$(types UserRegistered)"
consumer reservations-events "$(types RideStarted)"
consumer availability-events "$(types VehiclePurchased VehicleRetired ReservationCancelled ReservationExpired RideFinished VehicleBatteryLow VehicleMaintenanceRequired)"
consumer telemetry-events    "$(types VehiclePurchased RideFinished MaintenanceTaskCompleted VehicleReturnedToService)"
consumer maintenance-events  "$(types VehicleBatteryLow VehicleMaintenanceRequired)"
consumer relocation-events   "$(types DemandHotspotDetected)"
consumer history-events      '{"source":[{"prefix":"urbanmove."}],"detail-type":[{"anything-but":["TelemetryReported","ReservationRejected","DemandHotspotDetected"]}]}'
consumer reservation-expiry  "$(types VehicleReserved ReservationConfirmed)" 600
consumer maintenance-detector "$(types TelemetryReported IncidentReported)"
consumer datalake-ingest     '{"source":[{"prefix":"urbanmove."}]}'

# ----------------------------------------------------------------------------- Semillas
log "Datos semilla: zonas de Las Palmas de Gran Canaria"
seed_zone() {
  awslocal dynamodb put-item --table-name urbanmove-zones --item "$1" >/dev/null
}
seed_zone '{"zone_id":{"S":"triana"},"name":{"S":"Triana"},"center":{"M":{"lat":{"N":"28.1036"},"lon":{"N":"-15.4153"}}},"radius_m":{"N":"400"},"capacity":{"N":"20"},"parking_allowed":{"BOOL":true},"active":{"BOOL":true}}'
seed_zone '{"zone_id":{"S":"vegueta"},"name":{"S":"Vegueta"},"center":{"M":{"lat":{"N":"28.1003"},"lon":{"N":"-15.4136"}}},"radius_m":{"N":"350"},"capacity":{"N":"15"},"parking_allowed":{"BOOL":true},"active":{"BOOL":true}}'
seed_zone '{"zone_id":{"S":"mesa-y-lopez"},"name":{"S":"Mesa y López"},"center":{"M":{"lat":{"N":"28.1323"},"lon":{"N":"-15.4335"}}},"radius_m":{"N":"500"},"capacity":{"N":"25"},"parking_allowed":{"BOOL":true},"active":{"BOOL":true}}'
seed_zone '{"zone_id":{"S":"las-canteras"},"name":{"S":"Las Canteras"},"center":{"M":{"lat":{"N":"28.1410"},"lon":{"N":"-15.4352"}}},"radius_m":{"N":"600"},"capacity":{"N":"30"},"parking_allowed":{"BOOL":true},"active":{"BOOL":true}}'

log "Listo"
