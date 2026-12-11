{{/* The agent container's environment, one list: the agent Deployment includes it, and so
     does every other pod that must run with exactly the serving configuration. Entries sit at
     column 0; the caller indents them (nindent). One list means no second copy to drift and no
     duplicate name. */}}
{{- define "mainframe-rag.agentEnv" -}}
- name: QDRANT_URL
  value: {{ include "mainframe-rag.qdrantUrl" . | quote }}
- name: QDRANT_API_KEY
  valueFrom:
    secretKeyRef:
      key: read-only-api-key
      name: {{ include "mainframe-rag.qdrantSecretName" . }}
- name: EMBED_BASE_URL
  value: {{ .Values.models.embedding.baseUrl | quote }}
- name: EMBED_MODEL
  value: {{ .Values.models.embedding.model | quote }}
- name: DENSE_DIM
  value: {{ .Values.models.embedding.dimension | quote }}
- name: EMBED_MODEL_REVISION
  value: {{ .Values.models.embedding.revision | quote }}
{{- /* The same value as the ingest Job; absent keeps the Settings default. */}}
{{- if hasKey .Values.models.embedding "maxInputChars" }}
- name: EMBED_MAX_INPUT_CHARS
  value: {{ .Values.models.embedding.maxInputChars | int64 | toString | quote }}
{{- end }}
- name: LLM_BASE_URL
  value: {{ .Values.models.reasoning.baseUrl | quote }}
- name: LLM_MODEL_REASONING
  value: {{ .Values.models.reasoning.model | quote }}
{{- $reasoningEnv := dict "maxModelLen" "LLM_MAX_MODEL_LEN" "reservedOutputTokens" "LLM_RESERVED_OUTPUT_TOKENS" "thinkingReserveTokensSimple" "LLM_THINKING_RESERVE_TOKENS_SIMPLE" "thinkingReserveTokensComplex" "LLM_THINKING_RESERVE_TOKENS_COMPLEX" "reasoningEffortSimple" "LLM_REASONING_EFFORT_SIMPLE" "reasoningEffortComplex" "LLM_REASONING_EFFORT_COMPLEX" "reasoningEfforts" "LLM_REASONING_EFFORTS" "stream" "LLM_STREAM" "effortTransport" "LLM_EFFORT_TRANSPORT" "tokenCountSource" "LLM_TOKEN_COUNT_SOURCE" "codingModeEnabled" "ANSWER_CODING_MODE_ENABLED" "splModeEnabled" "ANSWER_SPL_MODE_ENABLED" "chatImagesEnabled" "CHAT_IMAGES_ENABLED" "imageTokenReserve" "LLM_IMAGE_TOKEN_RESERVE" }}
{{- /* The window reaches 7 digits: a whole number goes through int64, or toString renders
       it in exponent form (1.048576e+06); strings and booleans render as before. */}}
{{- range $field, $name := $reasoningEnv }}
{{- if hasKey $.Values.models.reasoning $field }}
{{- $value := index $.Values.models.reasoning $field }}
- name: {{ $name }}
  value: {{ if and (kindIs "float64" $value) (eq (floor $value) $value) }}{{ int64 $value | toString | quote }}{{ else }}{{ $value | toString | quote }}{{ end }}
{{- end }}
{{- end }}
{{- /* Image limits reach 7-8 digits: int64 first, or toString
       renders the YAML number in exponent form (2.097152e+06). */}}
{{- $imageEnv := dict "chatImageMaxBytes" "CHAT_IMAGE_MAX_BYTES" "chatImageMaxCount" "CHAT_IMAGE_MAX_COUNT" "chatImageMaxPixels" "CHAT_IMAGE_MAX_PIXELS" }}
{{- range $field, $name := $imageEnv }}
{{- if hasKey $.Values.models.reasoning $field }}
- name: {{ $name }}
  value: {{ index $.Values.models.reasoning $field | int64 | toString | quote }}
{{- end }}
{{- end }}
{{- $chatEnv := dict "chatMaxTurns" "CHAT_MAX_TURNS" "chatMaxPriorTurnChars" "CHAT_MAX_PRIOR_TURN_CHARS" "followupAnchorEnabled" "CHAT_FOLLOWUP_ANCHOR_ENABLED" "answerHitLimit" "ANSWER_HIT_LIMIT" "retrieveMaxChunksPerDoc" "RETRIEVE_MAX_CHUNKS_PER_DOC" "answerSelectEnabled" "ANSWER_SELECT_ENABLED" "answerExpandEnabled" "ANSWER_EXPAND_ENABLED" "researchModeEnabled" "RESEARCH_MODE_ENABLED" }}
{{- range $field, $name := $chatEnv }}
{{- if hasKey $.Values.models.reasoning $field }}
- name: {{ $name }}
  value: {{ index $.Values.models.reasoning $field | toString | quote }}
{{- end }}
{{- end }}
{{- with .Values.models.reasoning.extraBody }}
- name: LLM_EXTRA_BODY
  value: {{ toJson . | quote }}
{{- end }}
{{- if hasKey .Values "requestDeadlineSeconds" }}
- name: REQUEST_DEADLINE_S
  value: {{ .Values.requestDeadlineSeconds | toString | quote }}
{{- end }}
{{- $requestEnv := dict "requestMaxConcurrent" "REQUEST_MAX_CONCURRENT" "requestQueueMax" "REQUEST_QUEUE_MAX" "requestQueueWaitSeconds" "REQUEST_QUEUE_WAIT_S" }}
{{- range $field, $name := $requestEnv }}
{{- if hasKey $.Values $field }}
- name: {{ $name }}
  value: {{ index $.Values $field | toString | quote }}
{{- end }}
{{- end }}
{{- /* Byte bounds go through int64 too (a values-file integer is a float64);
     the schema requires both, so they always render. */}}
{{- if lt (int64 .Values.requestBodyBudgetBytes) (int64 .Values.requestMaxBodyBytes) }}
{{- fail "requestBodyBudgetBytes must be at least requestMaxBodyBytes (REQUEST_BODY_BUDGET_BYTES >= REQUEST_MAX_BODY_BYTES)" }}
{{- end }}
- name: REQUEST_MAX_BODY_BYTES
  value: {{ int64 .Values.requestMaxBodyBytes | toString | quote }}
- name: REQUEST_BODY_BUDGET_BYTES
  value: {{ int64 .Values.requestBodyBudgetBytes | toString | quote }}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ include "mainframe-rag.otelEndpoint" . | quote }}
{{- if include "mainframe-rag.openobserveEnabled" . }}
- name: OTEL_EXPORTER_OTLP_HEADERS
  valueFrom:
    secretKeyRef:
      name: {{ include "mainframe-rag.openobserveSecretName" . }}
      key: otlp-headers
{{- end }}
- name: IMAGE_SHA
  value: {{ .Values.images.agent.tag | quote }}
- name: OTEL_DEPLOYMENT_ENVIRONMENT
  value: {{ .Values.tracing.deploymentEnvironment | quote }}
{{- if .Values.tracing.serviceName }}
- name: OTEL_SERVICE_NAME
  value: {{ .Values.tracing.serviceName | quote }}
{{- end }}
- name: METRICS_ENABLED
  value: {{ .Values.metrics.enabled | toString | quote }}
- name: CHAT_CONDENSE_ENABLED
  value: {{ .Values.models.reasoning.condenseEnabled | toString | quote }}
- name: RERANK_ENABLED
  value: {{ .Values.models.rerank.enabled | toString | quote }}
- name: RERANK_BASE_URL
  value: {{ .Values.models.rerank.baseUrl | quote }}
- name: RERANK_MODEL
  value: {{ .Values.models.rerank.model | quote }}
- name: RERANK_ENDPOINT_ORDER
  value: {{ .Values.models.rerank.endpointOrder | quote }}
{{- if .Values.gateway.apiKeySecretName }}
- name: LLM_API_KEY
  valueFrom:
    secretKeyRef:
      key: {{ .Values.gateway.apiKeySecretKey | default "llm-api-key" | quote }}
      name: {{ .Values.gateway.apiKeySecretName }}
- name: EMBED_API_KEY
  valueFrom:
    secretKeyRef:
      key: {{ .Values.gateway.apiKeySecretKey | default "embed-api-key" | quote }}
      name: {{ .Values.gateway.apiKeySecretName }}
- name: RERANK_API_KEY
  valueFrom:
    secretKeyRef:
      key: {{ .Values.gateway.apiKeySecretKey | default "rerank-api-key" | quote }}
      name: {{ .Values.gateway.apiKeySecretName }}
{{- end }}
{{- if include "mainframe-rag.feedbackEnabled" . }}
- name: FEEDBACK_ENABLED
  value: "true"
- name: FEEDBACK_URL
  value: http://rag-feedback:8080
- name: FEEDBACK_API_KEY
  valueFrom:
    secretKeyRef:
      key: service-token
      name: {{ .Values.feedback.secretName }}
{{- end }}
{{- if include "mainframe-rag.zosReadEnabled" . }}
# z/OS dataset reads (ADR-0012): emitted only when the bridge renders.
# The agent holds the bearer only, never the z/OS ID.
- name: ZOWE_MCP_ENABLED
  value: "true"
- name: ZOWE_MCP_BASE_URL
  value: http://rag-mcp-ftp:8081
- name: ZOWE_MCP_AUTH_TOKEN
  valueFrom:
    secretKeyRef:
      key: bridge-token
      name: {{ .Values.zosRead.bridgeToken.secretName }}
# A read is planned only for a request whose X-Zos-Pipe-Secret
# header equals this value (the docs Pipe's).
- name: ZOWE_MCP_PIPE_SECRET
  valueFrom:
    secretKeyRef:
      key: pipe-secret
      name: {{ .Values.zosRead.pipeSecret.secretName }}
- name: ZOWE_MCP_DRY_RUN
  value: {{ .Values.zosRead.dryRun | default false | toString | quote }}
{{- end }}
{{- if include "mainframe-rag.toolResearchEnabled" . }}
# Tool-directed research (ADR-0017 D10): the mode and the operator's tool
# list. The docs Pipe's entry switch comes from the same chart values.
- name: TOOL_RESEARCH_ENABLED
  value: "true"
{{- with .Values.toolResearch.tools }}
- name: TOOL_RESEARCH_TOOLS
  value: {{ join "," . | quote }}
{{- end }}
{{- with (.Values.toolResearch.pipeSecret | default dict).secretName }}
# A tool-research request is taken only when its X-Zos-Pipe-Secret header
# equals this value (the mode's secret, which the docs Pipe's entry sends
# there in the z/OS read's place); the z/OS read's secret is refused on it.
- name: TOOL_RESEARCH_ENTRY_SECRET
  valueFrom:
    secretKeyRef:
      key: pipe-secret
      name: {{ . }}
{{- end }}
{{- if include "mainframe-rag.toolResearchSplunk" . }}
# splunk_search (ADR-0017 D4): the agent is the Splunk gateway's second caller,
# with a bearer of its own, never Open WebUI's.
- name: TOOL_RESEARCH_SPLUNK_URL
  value: "http://rag-splunk-gateway:8080"
- name: TOOL_RESEARCH_SPLUNK_SECRET
  valueFrom:
    secretKeyRef:
      key: agent-secret
      name: {{ .Values.toolResearch.splunk.secretName }}
{{- end }}
{{- if include "mainframe-rag.toolResearchGitlab" . }}
# read_file and read_job_log (ADR-0017 D4): the agent is the GitLab gateway's
# second caller, with a bearer of its own, never Open WebUI's.
- name: TOOL_RESEARCH_GITLAB_URL
  value: "http://rag-gitlab-gateway:8080"
- name: TOOL_RESEARCH_GITLAB_SECRET
  valueFrom:
    secretKeyRef:
      key: agent-secret
      name: {{ .Values.toolResearch.gitlab.secretName }}
{{- end }}
{{- end }}
{{- if include "mainframe-rag.toolResearchPaced" . }}
# ADR-0017 D6: the operator's record of the paced check. splunk_search needs it, and it
# lifts the mode deadline's interim 300 s bound to the route timeout's (decided 2026-12-10).
- name: TOOL_RESEARCH_SPLUNK_PACED_CHECK
  value: "true"
{{- end }}
{{- if .Values.gateway.caConfigMapName }}
- name: SSL_CERT_FILE
  value: /etc/gateway-ca/ca-bundle.crt
{{- end }}
# glibc allocator tuning (docs/deploy.md): measured peak memory -25%
# and idle back near startup after image-chat bursts.
- name: MALLOC_ARENA_MAX
  value: "2"
- name: MALLOC_TRIM_THRESHOLD_
  value: "131072"
- name: MALLOC_MMAP_THRESHOLD_
  value: "131072"
{{- with include "mainframe-rag.tunablesEnv" (dict "pod" "agent" "ctx" $) }}
{{- trim . | nindent 0 }}
{{- end }}
{{- end -}}
