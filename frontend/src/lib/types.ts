// Shapes of the gateway's JSON (services/gateway/app/*). Keep in sync.

export type Role = "user" | "assistant";

export interface Conversation {
  id: string;
  title: string;
  created_at: number;
  updated_at: number;
  message_count: number;
}

export type TruncatedReason = "length" | "client_disconnect" | "otpm_cut" | "upstream_error" | null;

/** Phase 6 model pools (request field "model"). */
export type ModelId = "fast" | "smart";
/** Why fast answered a smart request (gpu_fallback=cpu). */
export type FallbackReason = "not_configured" | "down" | "full" | "upstream_error";

export interface Message {
  id: string;
  role: Role;
  content: string;
  tokens: number;
  created_at: number;
  truncated: boolean;
  truncated_reason: TruncatedReason;
  blocked: boolean;
  /** The pool that answered (assistant messages); null before Phase 6. */
  model?: ModelId | null;
  fallback_reason?: FallbackReason | null;
}

export interface ConversationDetail extends Conversation {
  messages: Message[];
}

export interface UsageNumbers {
  requests: number;
  input_tokens: number;
  output_tokens: number;
  concurrency: number;
}

export interface Me {
  user_id: string;
  role: "user" | "admin" | "grader" | "anonymous";
  tier: string;
  auth: "jwt" | "api_key";
  rate_limits_enabled: boolean;
  limits: UsageNumbers;
  remaining: UsageNumbers | null;
  caps: { max_output_tokens: number; max_tokens_policy: string; max_input_tokens: number; title_words?: number };
  /** Phase 6: available = configured and healthy; reason says why not. */
  models: { id: ModelId; available: boolean; reason?: string | null; slots?: number }[];
  /** cpu: an unavailable smart still answers, from fast. none: it fails (503). */
  gpu_fallback?: "cpu" | "none";
  /** SPEC ui_models: the models this deployment's chat offers (first = default). Absent = both. */
  ui_models?: ModelId[];
}

/** The SSE "done" event of POST /v1/conversations/{id}/messages. */
export interface DoneEvent {
  type: "done";
  output_tokens: number;
  thinking_tokens: number;
  ttft_ms: number | null;
  total_ms: number | null;
  tokens_per_second: number | null;
  truncated?: boolean;
  truncated_reason?: TruncatedReason;
  conversation_id?: string;
  message_id?: string;
  history_messages?: number;
  history_trimmed?: number;
  /** Phase 6: the pool that answered; fallback = smart was asked for, fast answered. */
  model?: ModelId;
  fallback?: boolean;
  fallback_reason?: FallbackReason | null;
}

export interface StreamErrorEvent {
  type: "error";
  error: string;
  status?: number;
  limit?: string | number;
  reason?: string;
  layer?: string;
  detail?: string;
  retry_after_s?: number;
}

export interface DeltaEvent {
  type: "delta";
  text: string;
}

export type StreamEvent = DeltaEvent | DoneEvent | StreamErrorEvent;

export interface AdminMinute {
  t: number;
  admitted: number;
  rejected: Record<string, number>;
  input_tokens: number;
  output_tokens: number;
}

export interface AdminUserRow {
  user_id: string;
  tier: string | null;
  requests: number;
  rejected: number;
  input_tokens: number;
  output_tokens: number;
  remaining: UsageNumbers | null;
}

export interface PoolLive {
  slots_busy: number | null;
  requests_queued: number | null;
  inference_up: boolean;
  slots_total: number;
  in_flight: number | null;
  admission_limit: number;
  healthy: boolean;
}

export interface AdminStats {
  now: number;
  live: {
    slots_busy: number | null;
    requests_queued: number | null;
    inference_up: boolean;
    slots_total: number;
    in_flight: number | null;
    admission_limit: number;
    redis_degraded: boolean;
    /** Phase 6: the same gauges per model pool (top level = fast). */
    pools?: Record<string, PoolLive>;
  };
  stats_enabled: boolean;
  stats_available: boolean;
  window_min: number;
  minutes: AdminMinute[];
  totals: { admitted: number; rejected: Record<string, number>; input_tokens: number; output_tokens: number } | null;
  users: AdminUserRow[];
  users_total: number;
}
