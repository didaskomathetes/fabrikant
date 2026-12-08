{{/* Base name of the release's objects. */}}
{{- define "steps.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 50 | trimSuffix "-" }}
{{- else if contains .Chart.Name .Release.Name }}
{{- .Release.Name | trunc 50 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 50 | trimSuffix "-" }}
{{- end }}
{{- end }}

{{- define "steps.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | quote }}
fabrikant.dev/installation: {{ .Values.installation | quote }}
{{- end }}

{{/* Image reference: digest wins over tag, the tag defaults to the appVersion. */}}
{{- define "steps.image" -}}
{{- if .Values.image.digest }}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest }}
{{- else }}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) }}
{{- end }}
{{- end }}

{{- define "steps.proxyName" -}}
{{- printf "%s-egress-proxy" (include "steps.fullname" .) }}
{{- end }}

{{/* Pods subject to isolation: execution pods (fabrikant.k8s.manifests.COMPONENT) and the check pod. */}}
{{- define "steps.isolatedComponents" -}}
[sandbox, netcheck]
{{- end }}

{{- define "steps.podSecurity" -}}
runAsNonRoot: true
runAsUser: {{ .Values.runAsUser }}
runAsGroup: {{ .Values.runAsGroup }}
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{- define "steps.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end }}

{{- define "steps.chatProxyName" -}}
{{- printf "%s-chat-egress-proxy" (include "steps.fullname" .) }}
{{- end }}

{{/* Chat pods (fabrikant.k8s.manifests.CHAT_COMPONENT) and their check pod: only the chat proxy. */}}
{{- define "steps.chatComponents" -}}
[chat-sandbox, chat-netcheck]
{{- end }}
