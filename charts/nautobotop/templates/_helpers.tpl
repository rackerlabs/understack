{{/*
Expand the name of the chart.
*/}}
{{- define "nautobotop.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "nautobotop.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "nautobotop.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "nautobotop.labels" -}}
helm.sh/chart: {{ include "nautobotop.chart" . }}
{{ include "nautobotop.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "nautobotop.selectorLabels" -}}
app.kubernetes.io/name: {{ include "nautobotop.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Whether the operator serves metrics. Always on when prometheus.enabled, since
the PrometheusRule alert needs the metric. Returns "true" or "".
*/}}
{{- define "nautobotop.metricsEnabled" -}}
{{- if or .Values.metrics.enabled .Values.prometheus.enabled }}true{{- end }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "nautobotop.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "nautobotop.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}
