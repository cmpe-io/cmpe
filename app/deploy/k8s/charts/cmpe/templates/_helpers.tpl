{{/* Common labels applied to every object */}}
{{- define "cmpe.labels" -}}
app.kubernetes.io/part-of: cmpe
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* Per-component selector labels. Pass a dict: (dict "ctx" . "name" "orchestrator") */}}
{{- define "cmpe.selectorLabels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
{{- end -}}

{{/* Fully-qualified image ref for a given repo (e.g. "cmpe-orchestrator") */}}
{{- define "cmpe.image" -}}
{{- $img := index . 0 -}}
{{- $ctx := index . 1 -}}
{{- printf "%s/%s/%s:%s" $ctx.Values.image.registry $ctx.Values.image.org $img $ctx.Values.image.tag -}}
{{- end -}}

{{/* imagePullSecrets block (renders nothing if list is empty) */}}
{{- define "cmpe.imagePullSecrets" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
{{ toYaml . | indent 2 }}
{{- end }}
{{- end -}}

{{/*
Pod-level securityContext. All CMPE images install a non-root user app:app at
UID:GID 1000:1000 in their Dockerfile. runAsNonRoot=true makes k8s refuse to
start a container that resolves to root. fsGroup=1000 ensures shared volumes
(emptyDir for analyzer model dirs) are group-writable by the pod, so the init
container's downloads stay readable by the main container.
*/}}
{{- define "cmpe.podSecurityContext" -}}
securityContext:
  runAsNonRoot: true
  runAsUser:    1000
  runAsGroup:   1000
  fsGroup:      1000
{{- end -}}
