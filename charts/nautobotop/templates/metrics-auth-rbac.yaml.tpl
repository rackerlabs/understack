{{- if and (include "nautobotop.metricsEnabled" .) .Values.metrics.secure }}
# With metrics.secure the operator only answers callers whose token is allowed
# to GET /metrics, which it checks with TokenReviews and SubjectAccessReviews.
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: {{ include "nautobotop.fullname" . }}-metrics-auth
  labels:
    {{- include "nautobotop.labels" . | nindent 4 }}
rules:
  - apiGroups:
      - authentication.k8s.io
    resources:
      - tokenreviews
    verbs:
      - create
  - apiGroups:
      - authorization.k8s.io
    resources:
      - subjectaccessreviews
    verbs:
      - create
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: {{ include "nautobotop.fullname" . }}-metrics-auth
  labels:
    {{- include "nautobotop.labels" . | nindent 4 }}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: {{ include "nautobotop.fullname" . }}-metrics-auth
subjects:
  - kind: ServiceAccount
    name: {{ include "nautobotop.serviceAccountName" . }}
    namespace: {{ .Release.Namespace }}
{{- end }}
