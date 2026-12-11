{{/*
Shared helpers; no general-purpose PodSpec framework. Protected defaults
(selectors, ports, probes, keys) stay in the resource templates, not values.
*/}}
{{- define "mainframe-rag.image" -}}
{{- $tagHint := ternary " (full git SHA)" "" (has .name (list "agent" "ingest")) -}}
{{ required (printf "images.%s.repository is required" .name) .image.repository }}{{ with .image.digest }}@{{ . }}{{ else }}:{{ required (printf "images.%s.tag is required%s" $.name $tagHint) $.image.tag }}{{ end }}
{{- end -}}

{{/* Site tunables (scripts/airgap/tunables.py): the pod's set keys as env entries in name
     order, nothing while none is set. The mapper writes tunables.<pod>.<KEY>; the schema
     refuses an unknown key, a key under a pod that does not read it and a value outside
     its range. A whole number goes through int64 (a values-file number is a float64,
     which toString would print in exponent form from 1e6 up). */}}
{{- define "mainframe-rag.tunablesEnv" -}}
{{- range $name, $value := (dig .pod (dict) (.ctx.Values.tunables | default (dict))) }}
- name: {{ $name }}
  value: {{ if and (kindIs "float64" $value) (eq (floor $value) $value) }}{{ int64 $value | toString | quote }}{{ else }}{{ $value | toString | quote }}{{ end }}
{{- end }}
{{- end -}}

{{- define "mainframe-rag.qdrantUrl" -}}
http://{{ required "qdrantRelease is required" .Values.qdrantRelease }}:6333
{{- end -}}

{{- define "mainframe-rag.qdrantSecretName" -}}
{{ required "qdrantRelease is required" .Values.qdrantRelease }}-apikey
{{- end -}}

{{- define "mainframe-rag.otelEndpoint" -}}
{{- if .Values.tracing.enabled -}}
{{- if .Values.tracing.endpoint -}}
{{ .Values.tracing.endpoint }}
{{- else -}}
http://openobserve:5080/api/default
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Switch helpers return "true" or nothing: a "false" string would be truthy. */}}
{{- define "mainframe-rag.openobserveEnabled" -}}
{{- if and .Values.tracing.enabled (not .Values.tracing.endpoint) -}}true{{- end -}}
{{- end -}}

{{- define "mainframe-rag.openobserveSecretName" -}}
{{ required "openobserve.credentialsSecretName is required (Secret with root-user-email, root-user-password, otlp-headers, metrics-auth)" .Values.openobserve.credentialsSecretName }}
{{- end -}}

{{- define "mainframe-rag.otelcolEnabled" -}}
{{- $prereq := and .Values.metrics.enabled (include "mainframe-rag.openobserveEnabled" .) -}}
{{- $enabled := $prereq -}}
{{- if kindIs "bool" .Values.metrics.collector.enabled -}}
{{- $enabled = .Values.metrics.collector.enabled -}}
{{- end -}}
{{- if and $enabled (not $prereq) -}}
{{- fail "metrics.collector.enabled=true requires metrics.enabled=true and the bundled OpenObserve (tracing.enabled=true, empty tracing.endpoint)" -}}
{{- end -}}
{{- if $enabled -}}true{{- end -}}
{{- end -}}

{{- define "mainframe-rag.serviceMonitorEnabled" -}}
{{- $enabled := .Values.metrics.enabled -}}
{{- if kindIs "bool" .Values.metrics.serviceMonitor.enabled -}}
{{- $enabled = .Values.metrics.serviceMonitor.enabled -}}
{{- end -}}
{{- if and $enabled (not .Values.metrics.enabled) -}}
{{- fail "metrics.serviceMonitor.enabled=true requires metrics.enabled=true: refusing to monitor a disabled exposition endpoint" -}}
{{- end -}}
{{- if $enabled -}}true{{- end -}}
{{- end -}}

{{/*
Off while z/OS reads are on (ADR-0012 D3(c)): the agent port also serves
/v1/chat and /v1/answer, which plan reads. In-namespace /metrics stays. Off too while
tool research lists splunk_search, read_file or read_job_log, whose caller paths are closed the
same way (ADR-0017 D4).
*/}}
{{- define "mainframe-rag.agentPlatformScrape" -}}
{{- if and .Values.metrics.enabled (not (include "mainframe-rag.zosReadEnabled" .)) (not (include "mainframe-rag.toolResearchSplunk" .)) (not (include "mainframe-rag.toolResearchGitlab" .)) -}}true{{- end -}}
{{- end -}}

{{- define "mainframe-rag.feedbackEnabled" -}}
{{- if .Values.feedback.enabled -}}
{{- if not .Values.networkPolicy.enabled -}}
{{- fail "feedback.enabled=true requires networkPolicy.enabled=true: the feedback store's agent-only ingress limit is the NetworkPolicy; refusing to expose it on a bearer token alone" -}}
{{- end -}}
{{- if not .Values.feedback.secretName -}}
{{- fail "feedback.secretName is required when feedback.enabled=true" -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/*
An explicit boolean openwebui.ratings.enabled wins (Helm's `default` would
read false as unset), else feedback.enabled.
*/}}
{{- define "mainframe-rag.openwebuiRatings" -}}
{{- $r := .Values.openwebui.ratings | default dict -}}
{{- if kindIs "bool" $r.enabled -}}
{{- if $r.enabled }}true{{ end -}}
{{- else if (.Values.feedback | default dict).enabled -}}
true
{{- end -}}
{{- end -}}

{{- define "mainframe-rag.openwebuiEnabled" -}}
{{- if .Values.openwebui.enabled -}}
{{- $o := .Values.openwebui -}}
{{- if and ($o.ratings | default dict).enabled (not .Values.feedback.enabled) -}}
{{- fail "openwebui.ratings.enabled=true requires feedback.enabled=true: Open WebUI ratings are stored only by the agent's feedback store (ADR-0005)" -}}
{{- end -}}
{{- $oidc := $o.oidc | default dict -}}
{{- $egress := $o.idpEgress | default dict -}}
{{- $missing := list -}}
{{- if not $o.secretName }}{{ $missing = append $missing "openwebui.secretName" }}{{ end -}}
{{- if not $o.host }}{{ $missing = append $missing "openwebui.host" }}{{ end -}}
{{- if not $oidc.providerUrl }}{{ $missing = append $missing "openwebui.oidc.providerUrl" }}{{ end -}}
{{- if not $oidc.clientId }}{{ $missing = append $missing "openwebui.oidc.clientId" }}{{ end -}}
{{- if not $oidc.allowedRoles }}{{ $missing = append $missing "openwebui.oidc.allowedRoles" }}{{ end -}}
{{- if not $oidc.adminRoles }}{{ $missing = append $missing "openwebui.oidc.adminRoles" }}{{ end -}}
{{- if not $egress.cidrs }}{{ $missing = append $missing "openwebui.idpEgress.cidrs" }}{{ end -}}
{{- if not (.Values.route.destinationCA | default "" | trim) }}{{ $missing = append $missing "route.destinationCA" }}{{ end -}}
{{- if $missing -}}
{{- fail (printf "Open WebUI is enabled by default (ADR-0008) but required site inputs are missing: %s. Set them, or opt out with --set openwebui.enabled=false (OPENWEBUI_ENABLED=false in airgap.env)." (join ", " $missing)) -}}
{{- end -}}
{{- $shape := list -}}
{{- if not $oidc.groupClaim }}{{ $shape = append $shape "openwebui.oidc.groupClaim" }}{{ end -}}
{{- if not $oidc.rolesClaim }}{{ $shape = append $shape "openwebui.oidc.rolesClaim" }}{{ end -}}
{{- if not ($oidc.emailClaim | default "" | trim) }}{{ $shape = append $shape "openwebui.oidc.emailClaim" }}{{ end -}}
{{- if not ($oidc.usernameClaim | default "" | trim) }}{{ $shape = append $shape "openwebui.oidc.usernameClaim" }}{{ end -}}
{{- if not ($oidc.scopes | default "" | trim) }}{{ $shape = append $shape "openwebui.oidc.scopes" }}{{ end -}}
{{- if not $egress.port }}{{ $shape = append $shape "openwebui.idpEgress.port" }}{{ end -}}
{{- if $shape -}}
{{- fail (printf "Open WebUI settings must not be empty or null: %s (a null port would open the IdP egress rule to every TCP port)." (join ", " $shape)) -}}
{{- end -}}
{{- /* The IdP issues the baseline role signed-in to every user (docs/deploy.md,
AD FS), so it, or *, in a role list would admit every signed-in user. */ -}}
{{- range $list := list ($oidc.allowedRoles | toString) ($oidc.adminRoles | toString) -}}
{{- range $role := splitList "," $list -}}
{{- if or (eq $role "*") (eq $role "signed-in") -}}
{{- fail "openwebui.oidc.allowedRoles and adminRoles must not contain * or the baseline role signed-in (every signed-in user carries it, so removing a user from the role groups would revoke nothing)" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- /* A fixed message, never the value: a schema pattern would make Helm print
the rejected value (a pasted key included). */ -}}
{{- with $oidc.caBundle -}}
{{- if not (regexMatch "^\\s*(-----BEGIN CERTIFICATE-----\\r?\\n[A-Za-z0-9+/=\\r\\n]+-----END CERTIFICATE-----\\s*)+$" (toString .)) -}}
{{- fail "openwebui.oidc.caBundle must hold only PEM certificates (-----BEGIN CERTIFICATE----- blocks, no key or other text); the value is not shown" -}}
{{- end -}}
{{- end -}}
{{- if not $o.retentionDays -}}
{{- fail "openwebui.retentionDays is required when openwebui.enabled=true: the purge sidecar enforces the chat retention window (ADR-0007 S2)" -}}
{{- end -}}
{{- if not (.Files.Get "files/openwebui/docs_pipe.py") -}}
{{- fail "openwebui.enabled=true needs the repository-owned docs Pipe (#1072) at charts/mainframe-rag/files/openwebui/docs_pipe.py; refusing a front end without its only model" -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/*
`replace` removes each optional block by exact text: the defines below must stay
byte-identical to their blocks in files/openwebui/proxy.nginx.conf (tests pin it).
*/}}
{{- define "mainframe-rag.openwebuiProxyConf" -}}
{{- $conf := .Files.Get "files/openwebui/proxy.nginx.conf" -}}
{{- if not (include "mainframe-rag.openwebuiRatings" .) -}}
{{- $conf = replace (include "mainframe-rag.openwebuiRatingsAllow" .) "" $conf -}}
{{- end -}}
{{- if not (include "mainframe-rag.chatImages" .) -}}
{{- $conf = replace (include "mainframe-rag.openwebuiChatImagesLocation" .) "" $conf -}}
{{- end -}}
{{- /* The proxy's 600 s idle limits never undercut the Route's timeout (ROUTE_TIMEOUT_S):
     above 600 s both take its value, after the removals above, whose text holds them too. */ -}}
{{- $route := int .Values.route.timeoutSeconds -}}
{{- if gt $route 600 -}}
{{- $conf = replace "proxy_read_timeout 600s;" (printf "proxy_read_timeout %ds;" $route) $conf -}}
{{- $conf = replace "proxy_send_timeout 600s;" (printf "proxy_send_timeout %ds;" $route) $conf -}}
{{- end -}}
{{- $conf -}}
{{- end -}}

{{/* The one owner of the Open WebUI chat-images switch: the Open WebUI env and the proxy body cap read it. */}}
{{- define "mainframe-rag.chatImages" -}}
{{- if and .Values.openwebui.enabled (eq (toString ((.Values.models).reasoning).chatImagesEnabled) "true") -}}
true
{{- end -}}
{{- end -}}

{{/* The Open WebUI side of the research-mode switch (ADR-0013 D5): the same value sets the
     agent's RESEARCH_MODE_ENABLED, so the docs Pipe lists its research entry only with it. */}}
{{- define "mainframe-rag.researchMode" -}}
{{- if and .Values.openwebui.enabled (eq (toString ((.Values.models).reasoning).researchModeEnabled) "true") -}}
true
{{- end -}}
{{- end -}}

{{- define "mainframe-rag.openwebuiChatImagesLocation" -}}
{{- print `
        # Pasted images (#1287), rendered only while chat images are on. The
        # browser resends every earlier image of a temporary chat each turn, so
        # the completions body carries the conversation's images: 8 images
        # (decision 7) x ceil(5242880 * 4 / 3) base64 bytes = 53.3 MiB, plus
        # the 1 MiB text cap above, is 54.3 MiB; rounded up to 55m. Every
        # directive of "location /" is repeated, the allow-list check included,
        # so the allow-list (E1) is unchanged: only this path's body cap grows.
        location = /api/chat/completions {
            client_max_body_size 55m;
            if ($owui_allowed = 0) {
                return 403 "denied\n";
            }
            proxy_pass http://owui_upstream;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $owui_connection;
            proxy_buffering off;
            proxy_read_timeout 600s;
            proxy_send_timeout 600s;
        }
` -}}
{{- end -}}

{{- define "mainframe-rag.openwebuiRatingsAllow" -}}
{{- print "        # The repository rating Action's two buttons only (#1255): the handler\n" -}}
{{- print "        # checks the Function is an active, surfaced Action; its id is fixed.\n" -}}
{{- print "        ~^/api/chat/actions/mainframe_rag_rating\\.(up|down)$ 1;\n" -}}
{{- end -}}


{{/*
Team-tool gateways (ADR-0010): one switch helper per gateway; teamGateways
lists the enabled ones as JSON specs that the shared templates range over.
*/}}
{{- define "mainframe-rag.splunkGatewayConfigPath" -}}/etc/mainframe-rag/splunk-gateway{{- end -}}

{{/*
The bearer-mode guard of a team gateway: ADR-0014 D4 guard (b), which ADR-0015 D7
applies to the Splunk gateway. In bearer mode the gateway knows no user. Every admin
role is an approved team role in both forms, because an Open WebUI admin reaches a tool
server and the Team model whatever is granted. Either the tool servers are granted to
the team group (teamTools.groupId), or every sign-in role is an approved team role too
(the z/OS role guard's rule); without the group, no role at all establishes nothing.
One rule and one message for every gateway; each gateway has its own approvedRoles,
because each list records another premise (ADR-0014 E4, ADR-0015 E1).
Arguments: root (the chart context), gateway (the teamTools key), decision (the record
the refusal cites). Renders nothing.
*/}}
{{- define "mainframe-rag.teamBearerGuard" -}}
{{- $t := .root.Values.teamTools | default dict -}}
{{- $s := index $t .gateway | default dict -}}
{{- $guardB := printf "teamTools.%s.enabled=true refused in bearer mode: every role in openwebui.oidc.adminRoles must be listed in teamTools.%s.approvedRoles, and every role in openwebui.oidc.allowedRoles too unless teamTools.groupId names the team group (%s); role names are not shown. Approve the roles after the premise review, or leave the gateway off (%s_GATEWAY_ENABLED=false in airgap.env)" .gateway .gateway .decision (upper .gateway) -}}
{{- $approved := $s.approvedRoles | default list -}}
{{- $oidc := .root.Values.openwebui.oidc | default dict -}}
{{- $teamOnly := splitList "," (toString ($oidc.adminRoles | default "")) -}}
{{- if not $t.groupId -}}
{{- $teamOnly = concat (splitList "," (toString ($oidc.allowedRoles | default ""))) $teamOnly -}}
{{- end -}}
{{- $checked := 0 -}}
{{- range $raw := $teamOnly -}}
{{- $role := trim $raw -}}
{{- if $role -}}
{{- $checked = add $checked 1 -}}
{{- if not (has $role $approved) -}}
{{- fail $guardB -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and (not $t.groupId) (not $checked) -}}
{{- fail $guardB -}}
{{- end -}}
{{- end -}}

{{- define "mainframe-rag.splunkGatewayEnabled" -}}
{{- $t := .Values.teamTools | default dict -}}
{{- $s := $t.splunk | default dict -}}
{{- if $s.enabled -}}
{{- if not .Values.openwebui.enabled -}}
{{- fail "teamTools.splunk.enabled=true requires openwebui.enabled=true: the gateway is offered only through an Open WebUI Team model (ADR-0010 TD1)" -}}
{{- end -}}
{{- $mode := $s.authMode | default "" -}}
{{- if not (has $mode (list "oidc" "bearer")) -}}
{{- fail "teamTools.splunk.authMode must be oidc or bearer" -}}
{{- end -}}
{{- if eq $mode "bearer" -}}
{{- include "mainframe-rag.teamBearerGuard" (dict "root" . "gateway" "splunk" "decision" "ADR-0015 D7, ADR-0014 D4 guard (b)") -}}
{{- end -}}
{{- $model := $t.model | default dict -}}
{{- $missing := list -}}
{{- if not $s.secretName }}{{ $missing = append $missing "teamTools.splunk.secretName" }}{{ end -}}
{{- if not ($s.config | default "" | trim) }}{{ $missing = append $missing "teamTools.splunk.config" }}{{ end -}}
{{- if not ($s.caBundle | default "" | trim) }}{{ $missing = append $missing "teamTools.splunk.caBundle" }}{{ end -}}
{{- if not ($s.splunkEgress | default dict).cidrs }}{{ $missing = append $missing "teamTools.splunk.splunkEgress.cidrs" }}{{ end -}}
{{- if and (eq $mode "oidc") (not ($s.idpEgress | default dict).cidrs) }}{{ $missing = append $missing "teamTools.splunk.idpEgress.cidrs" }}{{ end -}}
{{- if not ($model.egress | default dict).cidrs }}{{ $missing = append $missing "teamTools.model.egress.cidrs" }}{{ end -}}
{{- if not .Values.models.reasoning.baseUrl }}{{ $missing = append $missing "models.reasoning.baseUrl" }}{{ end -}}
{{- if not .Values.models.reasoning.model }}{{ $missing = append $missing "models.reasoning.model" }}{{ end -}}
{{- if not .Values.gateway.apiKeySecretName }}{{ $missing = append $missing "gateway.apiKeySecretName" }}{{ end -}}
{{- if $missing -}}
{{- fail (printf "teamTools.splunk.enabled=true but required inputs are missing: %s. Set them, or leave the gateway off (SPLUNK_GATEWAY_ENABLED=false in airgap.env)." (join ", " $missing)) -}}
{{- end -}}
{{- $shape := list -}}
{{- if not ($s.splunkEgress | default dict).port }}{{ $shape = append $shape "teamTools.splunk.splunkEgress.port" }}{{ end -}}
{{- if and (eq $mode "oidc") (not ($s.idpEgress | default dict).port) }}{{ $shape = append $shape "teamTools.splunk.idpEgress.port" }}{{ end -}}
{{- if not ($model.egress | default dict).port }}{{ $shape = append $shape "teamTools.model.egress.port" }}{{ end -}}
{{- if not ($model.apiKeySecretKey | default "") }}{{ $shape = append $shape "teamTools.model.apiKeySecretKey" }}{{ end -}}
{{- if $shape -}}
{{- fail (printf "Team-tool settings must not be empty or null: %s (a null port would open the egress rule to every TCP port)." (join ", " $shape)) -}}
{{- end -}}
{{- /* ADR-0010 TD3: the Team model reads Open WebUI's own per-leg key, never the
shared key or another leg's. */ -}}
{{- if has ($model.apiKeySecretKey | default "") (compact (list .Values.gateway.apiKeySecretKey "llm-api-key" "embed-api-key" "rerank-api-key" "context-llm-api-key")) -}}
{{- fail "teamTools.model.apiKeySecretKey must name Open WebUI's own LiteLLM key (ADR-0010 TD3), not the shared gateway.apiKeySecretKey or another model leg's key" -}}
{{- end -}}
{{- if and .Values.gateway.caConfigMapName (.Values.openwebui.oidc | default dict).caBundle -}}
{{- fail "teamTools.splunk.enabled=true with gateway.caConfigMapName: Open WebUI then trusts that complete bundle to reach LiteLLM, so put the IdP CA into it and leave openwebui.oidc.caBundle unset (OPENWEBUI_IDP_CA_FILE)" -}}
{{- end -}}
{{- if not (regexMatch "^\\s*(-----BEGIN CERTIFICATE-----\\r?\\n[A-Za-z0-9+/=\\r\\n]+-----END CERTIFICATE-----\\s*)+$" (toString $s.caBundle)) -}}
{{- fail "teamTools.splunk.caBundle must hold only PEM certificates (-----BEGIN CERTIFICATE----- blocks, no key or other text); the value is not shown" -}}
{{- end -}}
{{- /* The configuration is the site's file; the chart checks only what ties it
to this render. The gateway checks the rest at start (exit 2 names the key). */ -}}
{{- $cfg := fromJson (toString $s.config) -}}
{{- if or (not (kindIs "map" $cfg)) (hasKey $cfg "Error") -}}
{{- fail "teamTools.splunk.config must be one JSON object (the gateway configuration file); the value is not shown" -}}
{{- end -}}
{{- if ne (toString $cfg.gateway) "splunk" -}}
{{- fail "teamTools.splunk.config: key gateway must be \"splunk\"" -}}
{{- end -}}
{{- $backend := $cfg.backend | default dict -}}
{{- if not (kindIs "map" $backend) }}{{ $backend = dict }}{{ end -}}
{{- if ne (toString $backend.ca_file) (printf "%s/ca-bundle.crt" (include "mainframe-rag.splunkGatewayConfigPath" .)) -}}
{{- fail (printf "teamTools.splunk.config: backend.ca_file must be %s/ca-bundle.crt, where the chart mounts teamTools.splunk.caBundle" (include "mainframe-rag.splunkGatewayConfigPath" .)) -}}
{{- end -}}
{{- if and (eq $mode "oidc") (not $cfg.auth) -}}
{{- fail "teamTools.splunk.config: key auth is required in oidc mode" -}}
{{- end -}}
{{- with $cfg.token_exchange -}}
{{- if ne (toString (. | default dict).client_secret_env) "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET" -}}
{{- fail "teamTools.splunk.config: token_exchange.client_secret_env must be SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET (the chart feeds it from the Secret's token-exchange-client-secret)" -}}
{{- end -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{- define "mainframe-rag.gitlabGatewayConfigPath" -}}/etc/mainframe-rag/gitlab-gateway{{- end -}}

{{- define "mainframe-rag.gitlabGatewayEnabled" -}}
{{- $t := .Values.teamTools | default dict -}}
{{- $s := $t.gitlab | default dict -}}
{{- if $s.enabled -}}
{{- if not .Values.openwebui.enabled -}}
{{- fail "teamTools.gitlab.enabled=true requires openwebui.enabled=true: the gateway is offered only through an Open WebUI Team model (ADR-0010 TD1)" -}}
{{- end -}}
{{- $mode := $s.authMode | default "" -}}
{{- if not (has $mode (list "oidc" "bearer")) -}}
{{- fail "teamTools.gitlab.authMode must be oidc or bearer" -}}
{{- end -}}
{{- if eq $mode "bearer" -}}
{{- include "mainframe-rag.teamBearerGuard" (dict "root" . "gateway" "gitlab" "decision" "ADR-0014 D4 guard (b)") -}}
{{- end -}}
{{- $model := $t.model | default dict -}}
{{- $missing := list -}}
{{- if not $s.secretName }}{{ $missing = append $missing "teamTools.gitlab.secretName" }}{{ end -}}
{{- if not ($s.config | default "" | trim) }}{{ $missing = append $missing "teamTools.gitlab.config" }}{{ end -}}
{{- if not ($s.caBundle | default "" | trim) }}{{ $missing = append $missing "teamTools.gitlab.caBundle" }}{{ end -}}
{{- if not ($s.gitlabEgress | default dict).cidrs }}{{ $missing = append $missing "teamTools.gitlab.gitlabEgress.cidrs" }}{{ end -}}
{{- if and (eq $mode "oidc") (not ($s.idpEgress | default dict).cidrs) }}{{ $missing = append $missing "teamTools.gitlab.idpEgress.cidrs" }}{{ end -}}
{{- if not ($model.egress | default dict).cidrs }}{{ $missing = append $missing "teamTools.model.egress.cidrs" }}{{ end -}}
{{- if not .Values.models.reasoning.baseUrl }}{{ $missing = append $missing "models.reasoning.baseUrl" }}{{ end -}}
{{- if not .Values.models.reasoning.model }}{{ $missing = append $missing "models.reasoning.model" }}{{ end -}}
{{- if not .Values.gateway.apiKeySecretName }}{{ $missing = append $missing "gateway.apiKeySecretName" }}{{ end -}}
{{- if $missing -}}
{{- fail (printf "teamTools.gitlab.enabled=true but required inputs are missing: %s. Set them, or leave the gateway off (GITLAB_GATEWAY_ENABLED=false in airgap.env)." (join ", " $missing)) -}}
{{- end -}}
{{- $shape := list -}}
{{- if not ($s.gitlabEgress | default dict).port }}{{ $shape = append $shape "teamTools.gitlab.gitlabEgress.port" }}{{ end -}}
{{- if and (eq $mode "oidc") (not ($s.idpEgress | default dict).port) }}{{ $shape = append $shape "teamTools.gitlab.idpEgress.port" }}{{ end -}}
{{- if not ($model.egress | default dict).port }}{{ $shape = append $shape "teamTools.model.egress.port" }}{{ end -}}
{{- if not ($model.apiKeySecretKey | default "") }}{{ $shape = append $shape "teamTools.model.apiKeySecretKey" }}{{ end -}}
{{- if $shape -}}
{{- fail (printf "Team-tool settings must not be empty or null: %s (a null port would open the egress rule to every TCP port)." (join ", " $shape)) -}}
{{- end -}}
{{- /* ADR-0010 TD3: the Team model reads Open WebUI's own per-leg key, never the
shared key or another leg's. */ -}}
{{- if has ($model.apiKeySecretKey | default "") (compact (list .Values.gateway.apiKeySecretKey "llm-api-key" "embed-api-key" "rerank-api-key" "context-llm-api-key")) -}}
{{- fail "teamTools.model.apiKeySecretKey must name Open WebUI's own LiteLLM key (ADR-0010 TD3), not the shared gateway.apiKeySecretKey or another model leg's key" -}}
{{- end -}}
{{- if and .Values.gateway.caConfigMapName (.Values.openwebui.oidc | default dict).caBundle -}}
{{- fail "teamTools.gitlab.enabled=true with gateway.caConfigMapName: Open WebUI then trusts that complete bundle to reach LiteLLM, so put the IdP CA into it and leave openwebui.oidc.caBundle unset (OPENWEBUI_IDP_CA_FILE)" -}}
{{- end -}}
{{- if not (regexMatch "^\\s*(-----BEGIN CERTIFICATE-----\\r?\\n[A-Za-z0-9+/=\\r\\n]+-----END CERTIFICATE-----\\s*)+$" (toString $s.caBundle)) -}}
{{- fail "teamTools.gitlab.caBundle must hold only PEM certificates (-----BEGIN CERTIFICATE----- blocks, no key or other text); the value is not shown" -}}
{{- end -}}
{{- /* The configuration is the site's file; the chart checks only what ties it
to this render. The gateway checks the rest at start (exit 2 names the key). */ -}}
{{- $cfg := fromJson (toString $s.config) -}}
{{- if or (not (kindIs "map" $cfg)) (hasKey $cfg "Error") -}}
{{- fail "teamTools.gitlab.config must be one JSON object (the gateway configuration file); the value is not shown" -}}
{{- end -}}
{{- if ne (toString $cfg.gateway) "gitlab" -}}
{{- fail "teamTools.gitlab.config: key gateway must be \"gitlab\"" -}}
{{- end -}}
{{- $backend := $cfg.backend | default dict -}}
{{- if not (kindIs "map" $backend) }}{{ $backend = dict }}{{ end -}}
{{- if ne (toString $backend.ca_file) (printf "%s/ca-bundle.crt" (include "mainframe-rag.gitlabGatewayConfigPath" .)) -}}
{{- fail (printf "teamTools.gitlab.config: backend.ca_file must be %s/ca-bundle.crt, where the chart mounts teamTools.gitlab.caBundle" (include "mainframe-rag.gitlabGatewayConfigPath" .)) -}}
{{- end -}}
{{- if and (eq $mode "oidc") (not $cfg.auth) -}}
{{- fail "teamTools.gitlab.config: key auth is required in oidc mode" -}}
{{- end -}}
{{- with $cfg.token_exchange -}}
{{- if ne (toString (. | default dict).client_secret_env) "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET" -}}
{{- fail "teamTools.gitlab.config: token_exchange.client_secret_env must be GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET (the chart feeds it from the Secret's token-exchange-client-secret)" -}}
{{- end -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{- define "mainframe-rag.teamGateways" -}}
{{- $out := list -}}
{{- if include "mainframe-rag.splunkGatewayEnabled" . -}}
{{- $s := .Values.teamTools.splunk -}}
{{- $out = append $out (dict
  "name" "splunk"
  "title" "Splunk"
  "description" "Read-only Splunk searches from site templates (team gateway)"
  "module" "mainframe_rag.gateways.splunk"
  "configPath" (include "mainframe-rag.splunkGatewayConfigPath" .)
  "authMode" $s.authMode
  "authModeEnv" "SPLUNK_AUTH_MODE"
  "tokenEnv" "SPLUNK_MCP_TOKEN"
  "tokenKey" "splunk-mcp-token"
  "bearerEnv" "SPLUNK_GATEWAY_BEARER_SECRET"
  "exchangeEnv" "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"
  "secretName" $s.secretName
  "config" $s.config
  "caBundle" $s.caBundle
  "backendEgress" $s.splunkEgress
  "idpEgress" $s.idpEgress
  "resources" $s.resources) -}}
{{- end -}}
{{- if include "mainframe-rag.gitlabGatewayEnabled" . -}}
{{- $s := .Values.teamTools.gitlab -}}
{{- $out = append $out (dict
  "name" "gitlab"
  "title" "GitLab"
  "description" "Read-only GitLab projects, merge requests, issues and pipelines (team gateway)"
  "module" "mainframe_rag.gateways.gitlab"
  "configPath" (include "mainframe-rag.gitlabGatewayConfigPath" .)
  "authMode" $s.authMode
  "authModeEnv" "GITLAB_AUTH_MODE"
  "tokenEnv" "GITLAB_TOKEN"
  "tokenKey" "gitlab-token"
  "bearerEnv" "GITLAB_GATEWAY_BEARER_SECRET"
  "exchangeEnv" "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"
  "secretName" $s.secretName
  "config" $s.config
  "caBundle" $s.caBundle
  "backendEgress" $s.gitlabEgress
  "idpEgress" $s.idpEgress
  "resources" $s.resources) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
v0.13.4 reads a bearer key only inline, so it is the dependent-variable reference
$(MFR_<NAME>_GATEWAY_KEY) and the manifest never holds it. config is always an
object (null crashes v0.13.4 at start); empty access_grants are admin-only.
*/}}
{{- define "mainframe-rag.teamToolServerConnections" -}}
{{- $grants := list -}}
{{- with (.Values.teamTools | default dict).groupId -}}
{{- $grants = append $grants (dict "principal_type" "group" "principal_id" . "permission" "read") -}}
{{- end -}}
{{- $conns := list -}}
{{- range $g := (include "mainframe-rag.teamGateways" . | fromJsonArray) -}}
{{- $bearer := eq $g.authMode "bearer" -}}
{{- $conns = append $conns (dict
  "type" "mcp"
  "url" (printf "http://rag-%s-gateway:8080/mcp" $g.name)
  "path" ""
  "auth_type" (ternary "bearer" "system_oauth" $bearer)
  "key" (ternary (printf "$(MFR_%s_GATEWAY_KEY)" (upper $g.name)) "" $bearer)
  "config" (dict "enable" true "access_grants" $grants)
  "info" (dict "id" $g.name "name" $g.title "description" $g.description)) -}}
{{- end -}}
{{- toJson $conns -}}
{{- end -}}

{{/*
The one owner of the chart's z/OS render refusals (ADR-0012 D3-D7); messages name keys,
never values. Admin roles are checked too: an admin role alone signs a user in.
*/}}
{{- define "mainframe-rag.zosBridgeCaPath" -}}/etc/mainframe-rag/mcp-ftp{{- end -}}

{{- define "mainframe-rag.zosReadEnabled" -}}
{{- $z := .Values.zosRead | default dict -}}
{{- if $z.enabled -}}
{{- $guard := "z/OS reads are limited to signed-in team members (ADR-0012 D3 guard (c)); change it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- if not .Values.networkPolicy.enabled -}}
{{- fail (printf "zosRead.enabled=true refused with networkPolicy.enabled=false (AGENT_NETWORK_POLICY): %s" $guard) -}}
{{- end -}}
{{- if .Values.networkPolicy.allowedNamespaces -}}
{{- fail (printf "zosRead.enabled=true refused with networkPolicy.allowedNamespaces set (AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES): %s" $guard) -}}
{{- end -}}
{{- if .Values.openwebui.enabled -}}
{{- /* ADR-0012 D3(d): the Pipe's "RAG_ZOS_AUDIT_TAG" literal marks the audit-tag
code; without it reads would be unattributed. */ -}}
{{- if not (contains "\"RAG_ZOS_AUDIT_TAG\"" (.Files.Get "files/openwebui/docs_pipe.py")) -}}
{{- fail "zosRead.enabled=true refused: the docs Pipe this chart ships has no z/OS audit tag (ADR-0012 D3(d)), so reads would be unattributed. z/OS reads need a release whose Pipe carries it (#1397); until then keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- end -}}
{{- $audit := $z.auditKey | default dict -}}
{{- if not $audit.secretName -}}
{{- fail "zosRead.enabled=true refused without zosRead.auditKey.secretName: the docs Pipe tags every agent call with a keyed audit tag (ADR-0012 D3(d)) and answers nothing without its key. Create the Secret and set it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- end -}}
{{- if eq (toString $audit.secretName) (toString $z.secretName) -}}
{{- fail "zosRead.auditKey.secretName must not be zosRead.secretName: the Open WebUI pod must not reference the Secret that holds the z/OS ID" -}}
{{- end -}}
{{- if not $audit.key -}}
{{- fail "zosRead.auditKey.key must not be empty" -}}
{{- end -}}
{{- $approved := $z.approvedRoles | default list -}}
{{- $oidc := .Values.openwebui.oidc | default dict -}}
{{- range $raw := concat (splitList "," (toString ($oidc.allowedRoles | default ""))) (splitList "," (toString ($oidc.adminRoles | default ""))) -}}
{{- $role := trim $raw -}}
{{- if and $role (not (has $role $approved)) -}}
{{- fail "zosRead.enabled=true refused: every role in openwebui.oidc.allowedRoles and openwebui.oidc.adminRoles must be listed in zosRead.approvedRoles (ADR-0012 D3 guard (b)); role names are not shown. Approve the role after the premise review, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- end -}}
{{- end -}}
{{- else if not $z.dryRun -}}
{{- fail "zosRead.enabled=true with openwebui.enabled=false is accepted only with zosRead.dryRun=true: live reads need the docs Pipe's sign-in role list and audit tag (ADR-0012 D3). Set ZOS_READ_DRY_RUN=true, or turn Open WebUI on" -}}
{{- end -}}
{{- $token := $z.bridgeToken | default dict -}}
{{- if not $token.secretName -}}
{{- fail "zosRead.enabled=true refused without zosRead.bridgeToken.secretName: the bridge admits only callers with its bearer (ADR-0012 D4). Create the Secret (key bridge-token) and set it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- end -}}
{{- if or (eq (toString $token.secretName) (toString $z.secretName)) (eq (toString $token.secretName) (toString (($z.auditKey | default dict).secretName))) -}}
{{- fail "zosRead.bridgeToken.secretName must differ from zosRead.secretName and zosRead.auditKey.secretName: the bearer has its own Secret, rotation and readers" -}}
{{- end -}}
{{- /* Required even for a dry run without Open WebUI (a direct caller holds it). */ -}}
{{- $pipe := $z.pipeSecret | default dict -}}
{{- if not $pipe.secretName -}}
{{- fail "zosRead.enabled=true refused without zosRead.pipeSecret.secretName: the agent reads z/OS only for requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key pipe-secret) and set it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- end -}}
{{- if has (toString $pipe.secretName) (list (toString $z.secretName) (toString $token.secretName) (toString (($z.auditKey | default dict).secretName))) -}}
{{- fail "zosRead.pipeSecret.secretName must differ from zosRead.secretName, zosRead.bridgeToken.secretName and zosRead.auditKey.secretName: the Pipe secret has its own Secret, rotation and readers" -}}
{{- end -}}
{{- $f := $z.ftp | default dict -}}
{{- $pp := $f.passivePorts | default dict -}}
{{- $mode := $f.transportMode | default "" -}}
{{- if not (has $mode (list "ftps" "plain")) -}}
{{- fail "zosRead.ftp.transportMode must be ftps or plain: the operator pins the transport, with no fallback (ADR-0012 D5)" -}}
{{- end -}}
{{- $missing := list -}}
{{- if not $z.secretName }}{{ $missing = append $missing "zosRead.secretName" }}{{ end -}}
{{- /* Either list admits reads; with both empty the message names the member list. */ -}}
{{- if and (not $z.datasetAllowlist) (not $z.libraryAllowlist) }}{{ $missing = append $missing "zosRead.datasetAllowlist" }}{{ end -}}
{{- if not $f.host }}{{ $missing = append $missing "zosRead.ftp.host" }}{{ end -}}
{{- if not $f.hostIp }}{{ $missing = append $missing "zosRead.ftp.hostIp" }}{{ end -}}
{{- if or (not $pp.first) (not $pp.last) }}{{ $missing = append $missing "zosRead.ftp.passivePorts" }}{{ end -}}
{{- if and (eq $mode "ftps") (not ($f.caBundle | default "" | trim)) }}{{ $missing = append $missing "zosRead.ftp.caBundle" }}{{ end -}}
{{- if $missing -}}
{{- fail (printf "zosRead.enabled=true but required inputs are missing: %s. Set them, or leave z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)." (join ", " $missing)) -}}
{{- end -}}
{{- if or (not $f.port) (not $f.encoding) -}}
{{- fail "zosRead.ftp.port and zosRead.ftp.encoding must not be empty or null (a null port would open the egress rule to every TCP port)" -}}
{{- end -}}
{{- if gt (int $pp.first) (int $pp.last) -}}
{{- fail "zosRead.ftp.passivePorts.first must not be above zosRead.ftp.passivePorts.last" -}}
{{- end -}}
{{- if and (regexMatch "^([0-9]{1,3}\\.){3}[0-9]{1,3}$" (toString $f.host)) (ne (toString $f.host) (toString $f.hostIp)) -}}
{{- fail "zosRead.ftp.host is an IPv4 address that differs from zosRead.ftp.hostIp: the bridge reaches one z/OS host" -}}
{{- end -}}
{{- if and (eq $mode "plain") (not $f.plainAccepted) -}}
{{- fail "zosRead.ftp.transportMode=plain requires zosRead.ftp.plainAccepted=true: the site security owner's written acceptance of plain FTP (ADR-0012 D5)" -}}
{{- end -}}
{{- if and (eq $mode "ftps") (not (regexMatch "^\\s*(-----BEGIN CERTIFICATE-----\\r?\\n[A-Za-z0-9+/=\\r\\n]+-----END CERTIFICATE-----\\s*)+$" (toString $f.caBundle))) -}}
{{- fail "zosRead.ftp.caBundle must hold only PEM certificates (-----BEGIN CERTIFICATE----- blocks, no key or other text); the value is not shown" -}}
{{- end -}}
{{- $tools := $z.enabledTools | default list -}}
{{- if not $tools -}}
{{- fail "zosRead.enabledTools must name at least one approved tool (ADR-0012 D7)" -}}
{{- end -}}
{{- range $tools -}}
{{- if not (has . (list "dataset_read" "job_status" "jes_spool_read")) -}}
{{- fail "zosRead.enabledTools must be a subset of dataset_read, job_status, jes_spool_read (ADR-0012 D7)" -}}
{{- end -}}
{{- end -}}
{{- if and (or (has "job_status" $tools) (has "jes_spool_read" $tools)) (not $z.jesJobnamePrefixes) (not $z.jesOwnerPrefixes) -}}
{{- fail "zosRead.enabledTools names a JES tool but zosRead.jesJobnamePrefixes and zosRead.jesOwnerPrefixes are both empty: the bridge would deny every job" -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/*
The one owner of the chart's tool-research render refusals (ADR-0017 D4, D10); messages name
keys, never values. A tool switch is refused without the mode switch, without the entry's own
Secret and without its source's render guards. dataset_read's guards (approved roles, closed
caller paths, the read's own Secrets) are the z/OS read's, so this helper asks that owner
instead of repeating them, and they are all a read in the mode needs beyond the mode's own
secret; the manuals search is the agent's own retrieval and has none; splunk_search's are the
gateway's caller rules (toolResearchSplunkGuards), and read_file's and read_job_log's the
GitLab gateway's (toolResearchGitlabGuards). The entry's audit tag
is keyed by the z/OS read's key while that read is on, so a user has one tag, and by the
entry's own key otherwise.
*/}}
{{- define "mainframe-rag.toolResearchEnabled" -}}
{{- $t := .Values.toolResearch | default dict -}}
{{- $tools := $t.tools | default list -}}
{{- $catalogue := list "dataset_read" "manuals_search" "splunk_search" "read_file" "read_job_log" -}}
{{- range $tools -}}
{{- if not (has (toString .) $catalogue) -}}
{{- fail (printf "toolResearch.tools must be a subset of %s (ADR-0017 D3); tool names are not shown. Remove the name (TOOL_RESEARCH_TOOLS in airgap.env)" (join ", " $catalogue)) -}}
{{- end -}}
{{- end -}}
{{- if and $tools (not $t.enabled) -}}
{{- fail "toolResearch.tools is set while toolResearch.enabled=false: a tool switch needs the mode switch (ADR-0017 D10). Set TOOL_RESEARCH_ENABLED=true in airgap.env, or clear TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- if and (has "dataset_read" $tools) (not (include "mainframe-rag.zosReadEnabled" .)) -}}
{{- fail "toolResearch.tools names dataset_read without zosRead.enabled=true: the tool's render guards are the z/OS read's (ADR-0017 D4, D10; ADR-0012 D3). Turn z/OS reads on (ZOS_READ_ENABLED=true in airgap.env), or remove dataset_read from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- if and $t.enabled $tools -}}
{{- $z := .Values.zosRead | default dict -}}
{{- $zosAudit := $z.auditKey | default dict -}}
{{- $pipe := toString (($t.pipeSecret | default dict).secretName | default "") -}}
{{- $audit := $t.auditKey | default dict -}}
{{- $auditName := toString ($audit.secretName | default "") -}}
{{- if not $pipe -}}
{{- fail "toolResearch.tools lists a tool without toolResearch.pipeSecret.secretName: the agent answers a tool-research request only with the entry's own Pipe-held secret (ADR-0017 D4). Create the Secret (key pipe-secret) and set it (TOOL_RESEARCH_PIPE_SECRET in airgap.env), or clear TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- if has $pipe (compact (list $auditName (toString ($z.secretName | default "")) (toString (($z.bridgeToken | default dict).secretName | default "")) (toString (($z.pipeSecret | default dict).secretName | default "")) (toString ($zosAudit.secretName | default "")))) -}}
{{- fail "toolResearch.pipeSecret.secretName must differ from every zosRead Secret and from toolResearch.auditKey.secretName: the entry's secret has its own Secret, rotation and readers" -}}
{{- end -}}
{{- if include "mainframe-rag.zosReadEnabled" . -}}
{{- if and $auditName (or (ne $auditName (toString ($zosAudit.secretName | default ""))) (ne (toString ($audit.key | default "")) (toString ($zosAudit.key | default "")))) -}}
{{- fail "toolResearch.auditKey must be empty or name the Secret and key of zosRead.auditKey while zosRead.enabled=true: a user has one audit tag on every audit line (ADR-0017 D4). Clear TOOL_RESEARCH_AUDIT_SECRET, or set it and TOOL_RESEARCH_AUDIT_SECRET_KEY to the z/OS read's" -}}
{{- end -}}
{{- else if .Values.openwebui.enabled -}}
{{- if not $auditName -}}
{{- fail "toolResearch.tools lists a tool without toolResearch.auditKey.secretName while zosRead.enabled=false: the docs Pipe tags every tool-research call with a keyed audit tag (ADR-0017 D4) and makes no such call without its key. Create the Secret and set it (TOOL_RESEARCH_AUDIT_SECRET in airgap.env), or clear TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- if not $audit.key -}}
{{- fail "toolResearch.auditKey.key must not be empty" -}}
{{- end -}}
{{- end -}}
{{- if has "splunk_search" $tools -}}
{{- include "mainframe-rag.toolResearchSplunkGuards" . -}}
{{- end -}}
{{- if or (has "read_file" $tools) (has "read_job_log" $tools) -}}
{{- include "mainframe-rag.toolResearchGitlabGuards" . -}}
{{- end -}}
{{- end -}}
{{- if $t.enabled -}}
true
{{- end -}}
{{- end -}}

{{/*
splunk_search's render guards (ADR-0017 D4), the mapper's in model_config.tool_research_config
in the same order; messages name keys and rules, never values (the SMF names are site facts).
The agent is the Splunk gateway's second caller: the gateway is deployed, the agent has a
bearer Secret of its own (never Open WebUI's, the mode's or a z/OS read's), the gateway's
fixed SMF templates have their site names (no default) on indexes the gateway may search
(it refuses to start otherwise), and everyone who can reach the mode
can already search what the gateway returns: every sign-in and admin role is an approved role
of the gateway, in either auth mode, with no group waiver (the agent sees no group on the
Docs path). Renders nothing.
*/}}
{{- define "mainframe-rag.toolResearchSplunkGuards" -}}
{{- $t := .Values.toolResearch | default dict -}}
{{- $s := $t.splunk | default dict -}}
{{- $team := (.Values.teamTools | default dict).splunk | default dict -}}
{{- $z := .Values.zosRead | default dict -}}
{{- if not (include "mainframe-rag.splunkGatewayEnabled" .) -}}
{{- fail "toolResearch.tools names splunk_search without teamTools.splunk.enabled=true: the tool reads through the Splunk gateway, as its second caller (ADR-0017 D4; ADR-0015). Deploy the gateway (SPLUNK_GATEWAY_ENABLED=true in airgap.env), or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- /* ADR-0017 D4: the caller paths of ADR-0012 D3 guard (c) are closed for this tool too. */ -}}
{{- $paths := "the agent's callers are limited to this namespace while it can search Splunk (ADR-0017 D4; ADR-0012 D3 guard (c)); change it, or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- if not .Values.networkPolicy.enabled -}}
{{- fail (printf "toolResearch.tools names splunk_search with networkPolicy.enabled=false (AGENT_NETWORK_POLICY): %s" $paths) -}}
{{- end -}}
{{- if .Values.networkPolicy.allowedNamespaces -}}
{{- fail (printf "toolResearch.tools names splunk_search with networkPolicy.allowedNamespaces set (AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES): %s" $paths) -}}
{{- end -}}
{{- $secret := toString ($s.secretName | default "") -}}
{{- if not $secret -}}
{{- fail "toolResearch.tools names splunk_search without toolResearch.splunk.secretName: the agent calls the Splunk gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 D4). Create the Secret (key agent-secret) and set it (TOOL_RESEARCH_SPLUNK_SECRET in airgap.env), or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- $others := list (toString ($team.secretName | default "")) (toString (($t.pipeSecret | default dict).secretName | default "")) (toString (($t.auditKey | default dict).secretName | default "")) (toString ($z.secretName | default "")) (toString (($z.bridgeToken | default dict).secretName | default "")) (toString (($z.pipeSecret | default dict).secretName | default "")) (toString (($z.auditKey | default dict).secretName | default "")) -}}
{{- if has $secret (compact $others) -}}
{{- fail "toolResearch.splunk.secretName must differ from teamTools.splunk.secretName, toolResearch.pipeSecret.secretName, toolResearch.auditKey.secretName and every zosRead Secret: the agent's gateway secret has its own Secret, rotation and readers" -}}
{{- end -}}
{{- $smf := $s.smf | default dict -}}
{{- if not $smf -}}
{{- fail "toolResearch.tools names splunk_search without a block in toolResearch.splunk.smf (smf30, smf14_15 or smf62_64): the gateway's SMF templates have no default site names (ADR-0017 D3). Set at least one (TOOL_RESEARCH_SPLUNK_SMF30, TOOL_RESEARCH_SPLUNK_SMF14_15 or TOOL_RESEARCH_SPLUNK_SMF62_64 in airgap.env), or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- $common := list "index" "sourcetype" "retention_days" "job" -}}
{{- $wanted := dict "smf30" (concat $common (list "step" "procstep" "program" "completion" "abend" "subtype")) "smf14_15" (concat $common (list "dataset" "record_type")) "smf62_64" (concat $common (list "dataset" "record_type")) -}}
{{- /* The gateway check above parsed the configuration; its backend is an object there. */ -}}
{{- $allowed := ((fromJson (toString $team.config)).backend | default dict).allowed_indexes | default list -}}
{{- range $source, $block := $smf -}}
{{- $want := index $wanted $source -}}
{{- $key := printf "TOOL_RESEARCH_SPLUNK_%s" (upper $source) -}}
{{- $exact := and (kindIs "map" $block) (eq (len (keys ($block | default dict))) (len $want)) -}}
{{- range $want -}}
{{- if not (and (kindIs "map" $block) (hasKey $block .)) }}{{ $exact = false }}{{ end -}}
{{- end -}}
{{- if not $exact -}}
{{- fail (printf "toolResearch.splunk.smf.%s must have exactly the keys %s (ADR-0017 D3); names and values are not shown (%s in airgap.env)" $source (join ", " $want) $key) -}}
{{- end -}}
{{- range $name, $value := $block -}}
{{- $text := toString $value -}}
{{- /* The shape only: the reserved names are the gateway's data file's (gateways/smf_templates.json),
     checked by validate and the deploy mapper with the gateway's own rule. */ -}}
{{- $rule := "a field name: a letter, then up to 63 of A-Z, a-z, 0-9 or '_'" -}}
{{- $fits := and (kindIs "string" $value) (regexMatch "^[A-Za-z][A-Za-z0-9_]{0,63}$" $text) -}}
{{- if eq $name "index" -}}
{{- $rule = "1 to 80 of A-Z, a-z, 0-9, '_' or '-', not starting with '-'" -}}
{{- $fits = and (kindIs "string" $value) (regexMatch "^[A-Za-z0-9_][A-Za-z0-9_-]{0,79}$" $text) -}}
{{- else if eq $name "sourcetype" -}}
{{- $rule = "1 to 128 of A-Z, a-z, 0-9, '_', '.', ':' or '-'" -}}
{{- $fits = and (kindIs "string" $value) (regexMatch "^[A-Za-z0-9_.:-]{1,128}$" $text) -}}
{{- else if eq $name "retention_days" -}}
{{- $rule = "an integer from 1 to 366" -}}
{{- $fits = and (not (kindIs "string" $value)) (regexMatch "^[0-9]{1,3}$" $text) -}}
{{- if $fits }}{{ $fits = and (ge (int $value) 1) (le (int $value) 366) }}{{ end -}}
{{- end -}}
{{- if not $fits -}}
{{- fail (printf "toolResearch.splunk.smf.%s.%s must be %s; the value is not shown (%s in airgap.env)" $source $name $rule $key) -}}
{{- end -}}
{{- end -}}
{{- if not (has (toString $block.index) $allowed) -}}
{{- fail (printf "toolResearch.splunk.smf.%s.index must be listed in backend.allowed_indexes of teamTools.splunk.config: the gateway refuses to start otherwise (ADR-0015 D2); the value is not shown (%s in airgap.env)" $source $key) -}}
{{- end -}}
{{- end -}}
{{- $approved := $team.approvedRoles | default list -}}
{{- $oidc := .Values.openwebui.oidc | default dict -}}
{{- range $raw := concat (splitList "," (toString ($oidc.allowedRoles | default ""))) (splitList "," (toString ($oidc.adminRoles | default ""))) -}}
{{- $role := trim $raw -}}
{{- if and $role (not (has $role $approved)) -}}
{{- fail "toolResearch.tools names splunk_search: every role in openwebui.oidc.allowedRoles and openwebui.oidc.adminRoles must be listed in teamTools.splunk.approvedRoles, in either gateway auth mode (ADR-0017 D4); role names are not shown. Approve the role after the premise review (SPLUNK_GATEWAY_APPROVED_ROLES in airgap.env), or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- end -}}
{{- /* ADR-0017 D6 and D10 step 5: no Splunk tool is offered before the paced check and an
     approved operation deadline. The operation deadline is the agent's TOOL_RESEARCH_DEADLINE_S
     tunable when set, else requestDeadlineSeconds; it must exceed 300 s (and lie below
     route.timeoutSeconds: mainframe-rag.toolResearchPaced). */ -}}
{{- $own := float64 (dig "agent" "TOOL_RESEARCH_DEADLINE_S" 0 (.Values.tunables | default dict)) -}}
{{- $operation := ternary $own (float64 (.Values.requestDeadlineSeconds | default 0)) (gt $own 0.0) -}}
{{- if not (and (eq ($s.pacedCheck | toString) "true") (gt $operation 300.0)) -}}
{{- fail "toolResearch.tools names splunk_search before ADR-0017 D6's precondition holds: no Splunk tool is offered before the paced check and an approved operation deadline (D10 step 5). It needs toolResearch.splunk.pacedCheck=true (TOOL_RESEARCH_SPLUNK_PACED_CHECK, the operator's record that the paced check passed) and an operation deadline above 300 s and below route.timeoutSeconds: set route.timeoutSeconds (ROUTE_TIMEOUT_S) to 302 or more and tunables.agent.TOOL_RESEARCH_DEADLINE_S above 300 and below it, or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- end -}}

{{/*
Whether the paced check is recorded (ADR-0017 D6), with the mode on or off: the agent gets the
record. Without it the mode deadline (tunables.agent.TOOL_RESEARCH_DEADLINE_S) keeps ADR-0017 D6's
interim bound (at most 299; the schema's range is the lifted one); with it the operation deadline
(that key, else requestDeadlineSeconds) lies below route.timeoutSeconds (decided 2026-12-10). The
mapper holds the same bounds (tunables.py, route_timeout).
*/}}
{{- define "mainframe-rag.toolResearchPaced" -}}
{{- $own := float64 (dig "agent" "TOOL_RESEARCH_DEADLINE_S" 0 (.Values.tunables | default dict)) -}}
{{- if ne (((.Values.toolResearch | default dict).splunk | default dict).pacedCheck | toString) "true" -}}
{{- if gt $own 299.0 -}}
{{- fail "tunables.agent.TOOL_RESEARCH_DEADLINE_S must be a number from 1 to 299 without toolResearch.splunk.pacedCheck=true: ADR-0017 D6's interim bound, which TOOL_RESEARCH_SPLUNK_PACED_CHECK=true (the operator's record that the paced check passed) lifts to below route.timeoutSeconds" -}}
{{- end -}}
{{- else -}}
{{- $operation := ternary $own (float64 (.Values.requestDeadlineSeconds | default 0)) (gt $own 0.0) -}}
{{- if ge $operation (float64 .Values.route.timeoutSeconds) -}}
{{- fail "the operation deadline (tunables.agent.TOOL_RESEARCH_DEADLINE_S, else requestDeadlineSeconds) must be below route.timeoutSeconds while toolResearch.splunk.pacedCheck=true: a tool-research turn's deadline must end before the route cut (ADR-0017 D6). Lower TOOL_RESEARCH_DEADLINE_S or REQUEST_DEADLINE_S, or raise ROUTE_TIMEOUT_S" -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/*
read_file's and read_job_log's render guards (ADR-0017 D4), the mapper's in
model_config._tool_research_gitlab in the same order; messages name keys, never values. The
agent is the GitLab gateway's second caller (ADR-0014 D4 as amended): the gateway is deployed,
the agent's callers are closed to this namespace, the agent has a bearer Secret of its own
(never Open WebUI's, the Splunk tool's, the mode's or a z/OS read's), sign-in roles are listed,
and every sign-in and admin role is an approved role of the gateway, in either auth mode, with
no group waiver (the agent sees no group on the Docs path). Renders nothing.
*/}}
{{- define "mainframe-rag.toolResearchGitlabGuards" -}}
{{- $t := .Values.toolResearch | default dict -}}
{{- $team := (.Values.teamTools | default dict).gitlab | default dict -}}
{{- $z := .Values.zosRead | default dict -}}
{{- if not (include "mainframe-rag.gitlabGatewayEnabled" .) -}}
{{- fail "toolResearch.tools names read_file or read_job_log without teamTools.gitlab.enabled=true: the tools read through the GitLab gateway, as its second caller (ADR-0017 D4; ADR-0014). Deploy the gateway (GITLAB_GATEWAY_ENABLED=true in airgap.env), or remove read_file and read_job_log from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- $paths := "the agent's callers are limited to this namespace while it can read GitLab (ADR-0017 D4; ADR-0012 D3 guard (c)); change it, or remove read_file and read_job_log from TOOL_RESEARCH_TOOLS" -}}
{{- if not .Values.networkPolicy.enabled -}}
{{- fail (printf "toolResearch.tools names read_file or read_job_log with networkPolicy.enabled=false (AGENT_NETWORK_POLICY): %s" $paths) -}}
{{- end -}}
{{- if .Values.networkPolicy.allowedNamespaces -}}
{{- fail (printf "toolResearch.tools names read_file or read_job_log with networkPolicy.allowedNamespaces set (AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES): %s" $paths) -}}
{{- end -}}
{{- $secret := toString (($t.gitlab | default dict).secretName | default "") -}}
{{- if not $secret -}}
{{- fail "toolResearch.tools names read_file or read_job_log without toolResearch.gitlab.secretName: the agent calls the GitLab gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 D4). Create the Secret (key agent-secret) and set it (TOOL_RESEARCH_GITLAB_SECRET in airgap.env), or remove read_file and read_job_log from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- $others := list (toString ($team.secretName | default "")) (toString (($t.splunk | default dict).secretName | default "")) (toString (($t.pipeSecret | default dict).secretName | default "")) (toString (($t.auditKey | default dict).secretName | default "")) (toString ($z.secretName | default "")) (toString (($z.bridgeToken | default dict).secretName | default "")) (toString (($z.pipeSecret | default dict).secretName | default "")) (toString (($z.auditKey | default dict).secretName | default "")) -}}
{{- if has $secret (compact $others) -}}
{{- fail "toolResearch.gitlab.secretName must differ from teamTools.gitlab.secretName, toolResearch.splunk.secretName, toolResearch.pipeSecret.secretName, toolResearch.auditKey.secretName and every zosRead Secret: the agent's gateway secret has its own Secret, rotation and readers" -}}
{{- end -}}
{{- $oidc := .Values.openwebui.oidc | default dict -}}
{{- /* Open WebUI's own guard and the schema already refuse an empty or blank list while it is on. */ -}}
{{- if not ($oidc.allowedRoles | default "" | trim) -}}
{{- fail "toolResearch.tools names read_file or read_job_log without openwebui.oidc.allowedRoles: no listed sign-in role establishes who reaches the tools (ADR-0017 D4; ADR-0014 D4 guard (b)). Set the sign-in roles (OPENWEBUI_OIDC_ALLOWED_ROLES in airgap.env), or remove read_file and read_job_log from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- $approved := $team.approvedRoles | default list -}}
{{- range $raw := concat (splitList "," (toString ($oidc.allowedRoles | default ""))) (splitList "," (toString ($oidc.adminRoles | default ""))) -}}
{{- $role := trim $raw -}}
{{- if and $role (not (has $role $approved)) -}}
{{- fail "toolResearch.tools names read_file or read_job_log: every role in openwebui.oidc.allowedRoles and openwebui.oidc.adminRoles must be listed in teamTools.gitlab.approvedRoles, in either gateway auth mode (ADR-0017 D4; ADR-0014 D4 guard (b), E4); role names are not shown. Approve the role after the premise review (GITLAB_GATEWAY_APPROVED_ROLES in airgap.env), or remove read_file and read_job_log from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Whether read_file or read_job_log renders: the mode is on (its guards passed) and either is listed. */}}
{{- define "mainframe-rag.toolResearchGitlab" -}}
{{- $tools := (.Values.toolResearch | default dict).tools | default list -}}
{{- if and (include "mainframe-rag.toolResearchEnabled" .) (or (has "read_file" $tools) (has "read_job_log" $tools)) -}}
true
{{- end -}}
{{- end -}}

{{/* Whether splunk_search renders: the mode is on (its guards passed) and the tool is listed. */}}
{{- define "mainframe-rag.toolResearchSplunk" -}}
{{- if and (include "mainframe-rag.toolResearchEnabled" .) (has "splunk_search" ((.Values.toolResearch | default dict).tools | default list)) -}}
true
{{- end -}}
{{- end -}}

{{/* The Open WebUI side of the tool-research switch (ADR-0017 D10): the docs Pipe lists its
     entry only while the agent can run the mode. The agent offers the operator's whole list
     when the bridge registers every z/OS tool on it, else nothing (D3,
     answer_tools.start_catalogue), and with nothing to offer it refuses every turn; so the
     entry needs the mode on, a tool listed, and every listed tool of $bridged among the
     bridge's tools. The manuals search is the agent's own retrieval and needs no
     registration. $bridged is the catalogue's z/OS names (a test pins it to the agent's
     table); a tool added to the catalogue with a bridge source adds its name there. */}}
{{- define "mainframe-rag.toolResearchEntry" -}}
{{- $tools := (.Values.toolResearch).tools | default list -}}
{{- $bridged := list "dataset_read" -}}
{{- $registered := (.Values.zosRead).enabledTools | default list -}}
{{- $offered := not (empty $tools) -}}
{{- range $tools -}}
{{- if and (has (toString .) $bridged) (not (has (toString .) $registered)) -}}
{{- $offered = false -}}
{{- end -}}
{{- end -}}
{{- if and .Values.openwebui.enabled (include "mainframe-rag.toolResearchEnabled" .) $offered -}}
true
{{- end -}}
{{- end -}}
