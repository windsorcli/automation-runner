{{/* Fails the render when two routines have the same name. */}}
{{- define "automation-runner.checkNames" -}}
{{- $seen := dict -}}
{{- range .Values.routines -}}
{{- if hasKey $seen .name -}}
{{- fail (printf "Give each routine a unique name. %q occurs more than one time." .name) -}}
{{- end -}}
{{- $_ := set $seen .name true -}}
{{- end -}}
{{- end -}}

{{/* Port of the broker. */}}
{{- define "automation-runner.mqttPort" -}}
{{- .Values.mqtt.egress.port | default (ternary 8883 1883 .Values.mqtt.tls.enabled) | int -}}
{{- end -}}

{{/* Labels that select the pod of one routine. Takes (dict "root" $ "name" .name). */}}
{{- define "automation-runner.selectorLabels" -}}
app.kubernetes.io/name: automation-runner
app.kubernetes.io/instance: {{ .root.Release.Name | quote }}
automation-runner.windsorcli.dev/routine: {{ .name | quote }}
{{- end -}}

{{- define "automation-runner.labels" -}}
{{ include "automation-runner.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ .root.Release.Service | quote }}
helm.sh/chart: {{ printf "%s-%s" .root.Chart.Name .root.Chart.Version | quote }}
{{- end -}}
