#!/usr/bin/env bash
# Inicialización de LocalStack: se ejecuta automáticamente cuando LocalStack
# está listo (montado en /etc/localstack/init/ready.d). Es idempotente.
#
# Crea el equivalente local de la infraestructura AWS: Data Lake, bus de
# eventos y tablas DynamoDB de cada microservicio, y carga datos semilla.
set -euo pipefail

BUCKET="urbanmove-datalake-local"
BUS="urbanmove-bus"

echo "[bootstrap] Data Lake: s3://$BUCKET"
awslocal s3 mb "s3://$BUCKET" 2>/dev/null || true
for zona in raw trusted curated; do
  awslocal s3api put-object --bucket "$BUCKET" --key "$zona/" >/dev/null
done

echo "[bootstrap] Bus de eventos: $BUS"
awslocal events describe-event-bus --name "$BUS" >/dev/null 2>&1 \
  || awslocal events create-event-bus --name "$BUS" >/dev/null

# create_table <nombre> <clave_hash>
create_table() {
  local name="$1" key="$2"
  if awslocal dynamodb describe-table --table-name "$name" >/dev/null 2>&1; then
    echo "[bootstrap] Tabla $name ya existe"
    return
  fi
  awslocal dynamodb create-table --table-name "$name" \
    --attribute-definitions "AttributeName=$key,AttributeType=S" \
    --key-schema "AttributeName=$key,KeyType=HASH" \
    --billing-mode PAY_PER_REQUEST >/dev/null
  echo "[bootstrap] Tabla $name creada"
}

create_table urbanmove-zones zone_id

echo "[bootstrap] Datos semilla: zonas"
seed_zone() {
  awslocal dynamodb put-item --table-name urbanmove-zones --item "$1" >/dev/null
}
seed_zone '{"zone_id":{"S":"triana"},"name":{"S":"Triana"},"center":{"M":{"lat":{"N":"28.1036"},"lon":{"N":"-15.4153"}}},"radius_m":{"N":"400"},"capacity":{"N":"20"},"parking_allowed":{"BOOL":true},"active":{"BOOL":true}}'
seed_zone '{"zone_id":{"S":"vegueta"},"name":{"S":"Vegueta"},"center":{"M":{"lat":{"N":"28.1003"},"lon":{"N":"-15.4136"}}},"radius_m":{"N":"350"},"capacity":{"N":"15"},"parking_allowed":{"BOOL":true},"active":{"BOOL":true}}'
seed_zone '{"zone_id":{"S":"mesa-y-lopez"},"name":{"S":"Mesa y López"},"center":{"M":{"lat":{"N":"28.1323"},"lon":{"N":"-15.4335"}}},"radius_m":{"N":"500"},"capacity":{"N":"25"},"parking_allowed":{"BOOL":true},"active":{"BOOL":true}}'
seed_zone '{"zone_id":{"S":"las-canteras"},"name":{"S":"Las Canteras"},"center":{"M":{"lat":{"N":"28.1410"},"lon":{"N":"-15.4352"}}},"radius_m":{"N":"600"},"capacity":{"N":"30"},"parking_allowed":{"BOOL":true},"active":{"BOOL":true}}'

echo "[bootstrap] Listo"
