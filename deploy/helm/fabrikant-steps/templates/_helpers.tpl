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

{{/* ConfigMap holding the installation's one egress allowlist value (`egressProxy.allowlist`, ADR 0051
   amendment 2026-12-10). Named after `installation`, so there is one per installation. An installation is a
   label value (may carry uppercase and '_'), so it is slugged to DNS-1123 (lowercase, every run outside
   [a-z0-9] -> '-'); the slug alone would map `Prod`/`prod` or `a_b`/`a.b` onto one ConfigMap (AlreadyExists
   on the second release, or a shared allowlist), so the first 8 hex digits of the SHA-256 of the raw
   installation are appended. */}}
{{- define "steps.allowlistConfigMap" -}}
{{- $inst := .Values.installation | toString -}}
{{- $slug := regexReplaceAll "[^a-z0-9]+" (lower $inst) "-" -}}
{{- $hash := $inst | sha256sum | trunc 8 -}}
{{- printf "%s-%s-egress-allowlist" $slug $hash -}}
{{- end }}

{{/* Chat pods (fabrikant.k8s.manifests.CHAT_COMPONENT) and their check pod: only the chat proxy. */}}
{{- define "steps.chatComponents" -}}
[chat-sandbox, chat-netcheck]
{{- end }}

{{- define "steps.memoryGatewayName" -}}
{{- printf "%s-memory-gateway" (include "steps.fullname" .) }}
{{- end }}
