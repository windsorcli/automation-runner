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

{{/* Address ranges of the cluster and the LAN that public egress excludes. */}}
{{- define "automation-runner.privateRanges" -}}
{{- toJson (dict
  "v4" (list "10.0.0.0/8" "172.16.0.0/12" "192.168.0.0/16" "169.254.0.0/16" "100.64.0.0/10")
  "v6" (list "fc00::/7" "fe80::/10")) -}}
{{- end -}}

{{/* Checks the http connection of one routine and returns its list as JSON. */}}
{{- define "automation-runner.httpHosts" -}}
{{- $hosts := list -}}
{{- $seen := dict -}}
{{- range (.connections | default dict).http | default list -}}
{{- if hasKey $seen .host -}}
{{- fail (printf "Give each host in connections.http of routine %q one entry. %q occurs more than one time." $.name .host) -}}
{{- end -}}
{{- $_ := set $seen .host true -}}
{{- if eq .host "*" -}}
{{- if or (hasKey . "port") (hasKey . "header") -}}
{{- fail (printf "Remove port and header from the \"*\" entry of routine %q. Open egress uses port 443 and sends no header." $.name) -}}
{{- end -}}
{{- $hosts = append $hosts (dict "host" "*") -}}
{{- else -}}
{{- $entry := dict "host" .host "port" (.port | default 443 | int) -}}
{{- with .header -}}
{{- $_ := set $entry "header" .name -}}
{{- $_ := set $entry "secretName" .secretName -}}
{{- $_ := set $entry "secretKey" (.secretKey | default "value") -}}
{{- end -}}
{{- $hosts = append $hosts $entry -}}
{{- end -}}
{{- end -}}
{{- toJson $hosts -}}
{{- end -}}

{{/* Ports of public egress for one routine, from the JSON of httpHosts. */}}
{{- define "automation-runner.httpPorts" -}}
{{- $ports := list -}}
{{- range (fromJsonArray .) -}}
{{- $ports = append $ports (ternary 443 (.port | default 443 | int) (eq .host "*")) -}}
{{- end -}}
{{- toJson ($ports | uniq) -}}
{{- end -}}

{{/* The hosts that a routine reaches: its http entries, and api.open-meteo.com for weather. */}}
{{- define "automation-runner.egressHosts" -}}
{{- $hosts := include "automation-runner.httpHosts" . | fromJsonArray -}}
{{- if hasKey (.connections | default dict) "weather" -}}
{{- $found := false -}}
{{- range $hosts -}}
{{- if and (eq .host "api.open-meteo.com") (eq (.port | default 443 | int) 443) -}}
{{- $found = true -}}
{{- end -}}
{{- end -}}
{{- if not $found -}}
{{- $hosts = append $hosts (dict "host" "api.open-meteo.com" "port" 443) -}}
{{- end -}}
{{- end -}}
{{- toJson $hosts -}}
{{- end -}}

{{/* The name of the location Secret, or an empty string when the chart sets no location. */}}
{{- define "automation-runner.locationSecret" -}}
{{- $location := .Values.location -}}
{{- if and $location.secretName (or $location.latitude $location.longitude) -}}
{{- fail "Set location.secretName, or location.latitude and location.longitude, not both." -}}
{{- end -}}
{{- if or (and $location.latitude (not $location.longitude)) (and $location.longitude (not $location.latitude)) -}}
{{- fail "Set location.latitude and location.longitude together." -}}
{{- end -}}
{{- if $location.secretName -}}
{{- $location.secretName -}}
{{- else if $location.latitude -}}
automations-location
{{- end -}}
{{- end -}}

{{/*
The MQTT subscribe filters of a routine: its own filters, then one for each Home Assistant event type.
*/}}
{{- define "automation-runner.subscribe" -}}
{{- $connections := .connections | default dict }}
{{- $mqtt := $connections.mqtt | default dict }}
{{- $ha := index $connections "home-assistant" | default dict }}
{{- $filters := $mqtt.subscribe | default list }}
{{- range $ha.events }}
{{- $filters = append $filters (printf "homeassistant-events/%s" .) }}
{{- end }}
{{- $filters | toJson }}
{{- end }}
