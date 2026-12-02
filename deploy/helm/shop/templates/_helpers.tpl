{{- define "shop.otelEnv" -}}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ .root.Values.otel.endpoint | quote }}
- name: OTEL_SERVICE_NAME
  value: {{ .service | quote }}
- name: OTEL_RESOURCE_ATTRIBUTES
  value: "service.namespace=shop,deployment.environment=dev"
{{- end -}}

{{- define "shop.faultEnv" -}}
- name: OPS_PANEL_ENABLED
  value: {{ .Values.faults.enabled | quote }}
- name: OPS_PANEL_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ .Values.faults.existingSecret | default "shop-ops" }}
      key: token
{{- end -}}

{{- define "shop.dbEnv" -}}
- name: DB_URL
  value: "jdbc:postgresql://postgres:5432/{{ .Values.postgres.database }}"
- name: DB_USER
  value: {{ .Values.postgres.user | quote }}
- name: DB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: shop-postgres
      key: password
- name: KAFKA_BOOTSTRAP
  value: "{{ .Values.kafka.cluster }}-kafka-bootstrap:9092"
{{- end -}}

{{- define "shop.springProbes" -}}
startupProbe:
  httpGet: {path: /actuator/health/liveness, port: http}
  periodSeconds: 5
  failureThreshold: 36
livenessProbe:
  httpGet: {path: /actuator/health/liveness, port: http}
  periodSeconds: 10
  failureThreshold: 3
readinessProbe:
  httpGet: {path: /actuator/health/readiness, port: http}
  periodSeconds: 5
  failureThreshold: 3
{{- end -}}
