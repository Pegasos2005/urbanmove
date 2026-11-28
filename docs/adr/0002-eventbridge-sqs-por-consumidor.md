# ADR-0002: EventBridge como bus de eventos con una cola SQS + DLQ por consumidor

- **Estado:** aceptada
- **Fecha:** 2026-11-26

## Contexto / problema

Los servicios emiten eventos de dominio que alimentan a otros servicios, a las Lambdas, al
historial y al Data Lake. Necesitamos:

- Desacoplar productores y consumidores (un consumidor caído no debe afectar al productor).
- No perder eventos críticos y poder reprocesar los fallidos.
- Que cada consumidor escale y falle de forma independiente.
- Funcionar en AWS Academy (sin crear roles IAM) y en local con LocalStack, con coste mínimo.

## Alternativas consideradas

1. **Llamadas HTTP directas** entre servicios. Acoplamiento fuerte; si el destino cae, el evento se pierde
   o el productor tiene que gestionar reintentos.
2. **SNS + SQS (fan-out).** Válido, pero el filtrado por contenido es más limitado y el enrutamiento
   queda repartido entre suscripciones.
3. **Kafka / MSK o RabbitMQ.** Potentes, pero requieren infraestructura siempre encendida (coste)
   y no están justificados para este volumen.
4. **EventBridge (bus `urbanmove-bus`) con reglas que envían a una cola SQS por consumidor, cada una
   con su DLQ.**
5. **EventBridge directo a los consumidores** (sin SQS). Sin buffer propio: si el consumidor no puede
   procesar, los reintentos dependen solo de EventBridge.

## Decisión

Alternativa 4.

- Los productores solo conocen el bus (`PutEvents`); no saben quién consume.
- Cada consumidor tiene **su regla** (filtro por `detail-type`/`source`), **su cola** y **su DLQ**
  (`maxReceiveCount = 5`, retención 14 días). Las Lambdas usan la cola como *event source mapping*.
- Los consumidores son **idempotentes** usando `event_id`.
- La regla de `datalake-ingest` captura todos los eventos `urbanmove.*`, de modo que el Data Lake
  recibe una copia completa sin que ningún productor lo sepa.
- La expiración de reservas usa una cola con `DelaySeconds = 600` como temporizador.

## Consecuencias

- ✅ Un consumidor caído (p. ej. `history`) no afecta a nadie: sus mensajes se acumulan en su cola y
  se procesan al volver. Es el escenario de fallo nº 1 de la demo.
- ✅ Los mensajes que fallan repetidamente quedan en la DLQ con su `correlation_id` para diagnóstico
  y se pueden reenviar (*redrive*).
- ✅ Escalado independiente: cada Lambda procesa su cola en paralelo; cada servicio ECS escala según
  la profundidad de su cola.
- ✅ Coste prácticamente nulo con el volumen del proyecto (pago por uso).
- ⚠️ Más recursos que gestionar (reglas, colas, DLQs, políticas) → se definen en Terraform con un módulo
  reutilizable por consumidor.
- ⚠️ Consistencia eventual: el historial o los data marts pueden ir unos segundos por detrás.
- ⚠️ Riesgo de *dual write* (guardar en DynamoDB y publicar el evento no es atómico). Mitigación: se
  publica tras persistir, con reintentos; los fallos se registran con `correlation_id`. Si se quiere
  garantía completa, se puede pasar a *outbox* con DynamoDB Streams (ampliación).
