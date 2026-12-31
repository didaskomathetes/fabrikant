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

{{/* Labels of the server pods and of the selectors that must reach them only (the server's Service and
NetworkPolicies): the chart's labels plus the component, so they never match a dispatcher pod. The server
Deployment's own selector stays `fabrikant.selectorLabels`: a Deployment selector is immutable, so a
`helm upgrade` of an existing release must not change it. */}}
{{- define "fabrikant.serverSelectorLabels" -}}
{{ include "fabrikant.selectorLabels" . }}
app.kubernetes.io/component: server
{{- end }}

{{- define "fabrikant.dispatcherSelectorLabels" -}}
{{ include "fabrikant.selectorLabels" . }}
app.kubernetes.io/component: dispatcher
{{- end }}

{{- define "fabrikant.dispatcherServiceAccountName" -}}
{{- default (printf "%s-dispatcher" (include "fabrikant.fullname" .)) (((.Values.dispatcher).serviceAccount).name) }}
{{- end }}

{{/* The run Job's ServiceAccount (#653): the run Job pods run under it and create the execution pods in
the step namespace (the fabrikant-steps chart binds it there via `executor.serviceAccounts`). */}}
{{- define "fabrikant.runJobServiceAccountName" -}}
{{- default (printf "%s-run-job" (include "fabrikant.fullname" .)) (((.Values.dispatcher).runJobServiceAccount).name) }}
{{- end }}

{{/* Pod affinity merged with the operator's `affinity` value: keeps the operator's affinity (node affinity,
other pod affinity terms) and appends terms to podAffinity.<key>. Input: dict `user` (the affinity value),
`key` (requiredDuringSchedulingIgnoredDuringExecution or preferredDuringSchedulingIgnoredDuringExecution) and
`terms` (the terms the chart adds). */}}
{{- define "fabrikant.affinity" -}}
{{- $affinity := .user | default dict | deepCopy -}}
{{- $podAffinity := get $affinity "podAffinity" | default dict | deepCopy -}}
{{- $terms := get $podAffinity .key | default list | deepCopy -}}
{{- $_ := set $podAffinity .key (concat $terms .terms) -}}
{{- $_ := set $affinity "podAffinity" $podAffinity -}}
{{- toYaml $affinity -}}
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

{{/* Settings of the Kubernetes sandbox runtime (empty dict when off): they belong to whoever executes
the runs — the server in the default mode, the dispatcher in dispatcher mode (ADR 0102). */}}
{{- define "fabrikant.k8sEnv" -}}
{{- $k := .Values.sandbox.kubernetes }}
{{- if $k.enabled }}
{{- $namespace := required "sandbox.kubernetes.namespace is required" $k.namespace }}
FABRIKANT_SANDBOX: "1"
FABRIKANT_SANDBOX_RUNTIME: kubernetes
FABRIKANT_SANDBOX_IMAGE: {{ required "sandbox.kubernetes.image is required" $k.image | quote }}
FABRIKANT_K8S_NAMESPACE: {{ $namespace | quote }}
FABRIKANT_K8S_INSTALLATION: {{ $k.installation | quote }}
FABRIKANT_K8S_NETWORK_ISOLATION: {{ $k.networkIsolation | quote }}
FABRIKANT_K8S_STARTUP_TIMEOUT: {{ $k.startupTimeoutSeconds | toString | quote }}
{{- if eq $k.networkIsolation "required" }}
FABRIKANT_K8S_PROXY_URL: {{ default (printf "http://steps-fabrikant-steps-egress-proxy.%s.svc:8888" $namespace) $k.proxyUrl | quote }}
FABRIKANT_K8S_GATE_IMAGE: {{ default (include "fabrikant.image" .) $k.gateImage | quote }}
{{- end }}
{{- if (.Values.chatMcp).enabled }}
FABRIKANT_K8S_CHAT_PROXY_URL: {{ default (printf "http://steps-fabrikant-steps-chat-egress-proxy.%s.svc:8888" $namespace) $k.chatProxyUrl | quote }}
{{- end }}
{{- end }}
{{- end }}

{{- define "fabrikant.chatMcpPort" -}}
{{- default 8766 ((.Values.chatMcp).port) -}}
{{- end }}

{{/* Secret with the chat MCP listener's certificate; empty: plain HTTP (also for reused values without `tls`). */}}
{{- define "fabrikant.chatMcpTlsSecret" -}}
{{- if (.Values.chatMcp).enabled }}{{ ((.Values.chatMcp).tls).secretName }}{{ end -}}
{{- end }}

{{- define "fabrikant.chatMcpPodSelector" -}}
{{- default (dict "fabrikant.dev/component" "chat-egress-proxy") ((.Values.chatMcp).chatProxyPodSelector) | toYaml -}}
{{- end }}

{{/* Settings of the chat copilot's MCP listener (empty dict when off): the server always serves the
endpoint, also in dispatcher mode — it is the one process that answers HTTP. */}}
{{- define "fabrikant.chatMcpEnv" -}}
{{- if (.Values.chatMcp).enabled }}
{{- if eq .Values.auth.mode "none" }}
{{- fail "chatMcp.enabled needs auth.mode local or oidc: the chat MCP endpoint never runs without authentication" }}
{{- end }}
FABRIKANT_CHAT_MCP_LISTEN: {{ printf "0.0.0.0:%d" (int (include "fabrikant.chatMcpPort" .)) | quote }}
{{- $tls := include "fabrikant.chatMcpTlsSecret" . }}
{{- if $tls }}
FABRIKANT_CHAT_MCP_TLS_CERT: /etc/fabrikant/chat-mcp-tls/tls.crt
FABRIKANT_CHAT_MCP_TLS_KEY: /etc/fabrikant/chat-mcp-tls/tls.key
FABRIKANT_CHAT_MCP_CA: /etc/fabrikant/chat-mcp-tls/ca.crt
{{- end }}
FABRIKANT_CHAT_MCP_URL: {{ printf "%s://%s-chat-mcp.%s.svc:%d" (ternary "https" "http" (not (empty $tls))) (include "fabrikant.fullname" .) .Release.Namespace (int (include "fabrikant.chatMcpPort" .)) | quote }}
{{- end }}
{{- end }}

{{- define "fabrikant.memoryGatewayUrl" -}}
{{- $gw := (.Values.memoryGateway) | default dict }}
{{- $explicit := $gw.url }}
{{- if $explicit }}
{{- $explicit }}
{{- else }}
{{- $ns := required "sandbox.kubernetes.namespace is required for the default memoryGateway.url" .Values.sandbox.kubernetes.namespace }}
{{- printf "http://steps-fabrikant-steps-memory-gateway.%s.svc:%d" $ns (int (default 8767 $gw.port)) }}
{{- end }}
{{- end }}

{{- define "fabrikant.memoryGatewayTokenSecret" -}}
{{- $gw := (.Values.memoryGateway) | default dict }}
{{- $secret := coalesce $gw.tokenSecret .Values.existingSecret }}
{{- required "memoryGateway.enabled needs memoryGateway.tokenSecret or existingSecret" $secret }}
{{- end }}

{{- define "fabrikant.memoryGatewayTokenKey" -}}
{{- $gw := (.Values.memoryGateway) | default dict }}
{{- default "FABRIKANT_MEMORY_GATEWAY_TOKEN" $gw.tokenKey }}
{{- end }}
