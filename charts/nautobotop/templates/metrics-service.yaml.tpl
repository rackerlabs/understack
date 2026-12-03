{{- if include "nautobotop.metricsEnabled" . }}
apiVersion: v1
kind: Service
metadata:
  name: {{ include "nautobotop.fullname" . }}-metrics
  labels:
    {{- include "nautobotop.labels" . | nindent 4 }}
    app.kubernetes.io/component: metrics
spec:
  type: ClusterIP
  ports:
    - name: metrics
      port: {{ .Values.metrics.port }}
      targetPort: metrics
      protocol: TCP
  selector:
    {{- include "nautobotop.selectorLabels" . | nindent 4 }}
{{- end }}
