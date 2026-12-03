{{- if .Values.prometheus.enabled }}
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: {{ include "nautobotop.fullname" . }}
  labels:
    {{- include "nautobotop.labels" . | nindent 4 }}
    {{- with .Values.prometheus.additionalLabels }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
spec:
  endpoints:
    - port: metrics
      path: /metrics
      interval: {{ .Values.prometheus.serviceMonitor.interval }}
      scrapeTimeout: {{ .Values.prometheus.serviceMonitor.scrapeTimeout }}
      {{- if .Values.metrics.secure }}
      scheme: https
      # The operator checks this token with a TokenReview and a
      # SubjectAccessReview, so Prometheus's service account must be allowed
      # to GET /metrics (kube-prometheus-stack's Prometheus ClusterRole is).
      bearerTokenFile: /var/run/secrets/kubernetes.io/serviceaccount/token
      tlsConfig:
        # The operator serves a self-signed certificate.
        insecureSkipVerify: true
      {{- end }}
  selector:
    matchLabels:
      {{- include "nautobotop.selectorLabels" . | nindent 6 }}
      app.kubernetes.io/component: metrics
{{- end }}
