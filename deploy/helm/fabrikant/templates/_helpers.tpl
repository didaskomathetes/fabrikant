{{/* Chart name, overridable. */}}
{{- define "fabrikant.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Base name of the release's objects. */}}
{{- define "fabrikant.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else if contains (include "fabrikant.name" .) .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name (include "fabrikant.name" .) | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}

{{- define "fabrikant.selectorLabels" -}}
app.kubernetes.io/name: {{ include "fabrikant.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "fabrikant.labels" -}}
{{ include "fabrikant.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | quote }}
{{- end }}

{{/* Image reference: digest wins over tag, the tag defaults to the appVersion. */}}
{{- define "fabrikant.image" -}}
{{- if .Values.image.digest }}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest }}
{{- else }}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) }}
{{- end }}
{{- end }}

{{- define "fabrikant.claimName" -}}
{{- default (printf "%s-data" (include "fabrikant.fullname" .)) .Values.persistence.existingClaim }}
{{- end }}

{{- define "fabrikant.serviceAccountName" -}}
{{- default (include "fabrikant.fullname" .) .Values.serviceAccount.name }}
{{- end }}

{{- define "fabrikant.postgresqlName" -}}
{{- printf "%s-postgresql" (include "fabrikant.fullname" . | trunc 52 | trimSuffix "-") }}
{{- end }}

{{/* Secret and key that hold FABRIKANT_DB_URL; empty when the server keeps SQLite on its volume. */}}
{{- define "fabrikant.dbUrlSecret" -}}
{{- if .Values.postgresql.enabled }}
{{- include "fabrikant.postgresqlName" . }}
{{- else }}
{{- required "postgresql.enabled=false needs database.existingSecret (the external database's URL)" .Values.database.existingSecret }}
{{- end }}
{{- end }}

{{- define "fabrikant.dbUrlKey" -}}
{{- ternary "url" .Values.database.urlKey .Values.postgresql.enabled }}
{{- end }}

{{/* Namespace of run, sandbox and proxy pods. */}}
{{- define "fabrikant.runnerNamespace" -}}
{{- default .Release.Namespace .Values.runner.namespace }}
{{- end }}

{{/* Installation label of the runner's objects (also in the runner settings). */}}
{{- define "fabrikant.installation" -}}
{{- include "fabrikant.fullname" . }}
{{- end }}

{{- define "fabrikant.proxyName" -}}
{{- printf "%s-egress-proxy" (include "fabrikant.fullname" . | trunc 50 | trimSuffix "-") }}
{{- end }}

{{- define "fabrikant.launcherName" -}}
{{- printf "%s-launcher" (include "fabrikant.fullname" . | trunc 54 | trimSuffix "-") }}
{{- end }}

{{- define "fabrikant.runName" -}}
{{- printf "%s-run" (include "fabrikant.fullname" . | trunc 59 | trimSuffix "-") }}
{{- end }}

{{/* Labels of runner objects: not the server's selector labels, or its Service would select the proxy. */}}
{{- define "fabrikant.runnerLabels" -}}
app.kubernetes.io/name: {{ include "fabrikant.name" . }}-runner
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | quote }}
{{- end }}

{{- define "fabrikant.runnerImage" -}}
{{- $repository := default .Values.image.repository .Values.runner.image.repository }}
{{- if .Values.runner.image.digest }}
{{- printf "%s@%s" $repository .Values.runner.image.digest }}
{{- else if .Values.runner.image.tag }}
{{- printf "%s:%s" $repository .Values.runner.image.tag }}
{{- else if .Values.runner.image.repository }}
{{- printf "%s:%s" $repository (default .Chart.AppVersion .Values.image.tag) }}
{{- else }}
{{- include "fabrikant.image" . }}
{{- end }}
{{- end }}

{{- define "fabrikant.sandboxImage" -}}
{{- $image := .Values.runner.sandboxImage }}
{{- $repository := required "runner.sandboxImage.repository is required when runner.enabled" $image.repository }}
{{- if $image.digest }}
{{- printf "%s@%s" $repository $image.digest }}
{{- else }}
{{- printf "%s:%s" $repository (required "runner.sandboxImage needs a digest or a tag" $image.tag) }}
{{- end }}
{{- end }}

{{/* Content of the settings file of the runner (fabrikant.k8s.settings.RunnerSettings). */}}
{{- define "fabrikant.runnerSettings" -}}
{{- $r := .Values.runner }}
{{- $settings := dict
  "namespace" (include "fabrikant.runnerNamespace" .)
  "installation" (include "fabrikant.installation" .)
  "workerImage" (include "fabrikant.runnerImage" .)
  "sandboxImage" (include "fabrikant.sandboxImage" .)
  "imagePullPolicy" .Values.image.pullPolicy
  "serviceAccount" (include "fabrikant.runName" .)
  "workerResources" $r.resources.worker
  "sandboxResources" $r.resources.sandbox
  "runAsUser" (int .Values.runAsUser)
  "runAsGroup" (int .Values.runAsGroup)
  "proxyService" (include "fabrikant.proxyName" .)
  "proxyPort" (int $r.egressProxy.port)
  "startupTimeoutSeconds" (int $r.startupTimeoutSeconds)
  "runTimeoutSeconds" (int $r.runTimeoutSeconds)
  "resultRetentionSeconds" (int $r.resultRetentionSeconds)
  "requireIsolation" $r.networkPolicy.enabled
  "dataSizeLimit" $r.dataSizeLimit }}
{{- with $r.existingSecret }}{{- $_ := set $settings "existingSecret" . }}{{- end }}
{{- with $r.env }}{{- $_ := set $settings "env" . }}{{- end }}
{{- with $r.runtimeClassName }}{{- $_ := set $settings "runtimeClassName" . }}{{- end }}
{{- with $r.nodeSelector }}{{- $_ := set $settings "nodeSelector" . }}{{- end }}
{{- with $r.tolerations }}{{- $_ := set $settings "tolerations" . }}{{- end }}
{{- with .Values.imagePullSecrets }}
{{- $names := list }}
{{- range . }}{{- $names = append $names .name }}{{- end }}
{{- $_ := set $settings "imagePullSecrets" $names }}
{{- end }}
{{- $settings | toPrettyJson }}
{{- end }}
