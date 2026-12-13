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

export interface Message {
  id: string;
  role: Role;
  content: string;
  tokens: number;
  created_at: number;
  truncated: boolean;
  truncated_reason: TruncatedReason;
  blocked: boolean;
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
  models: { id: string; available: boolean }[];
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
  };
  stats_enabled: boolean;
  stats_available: boolean;
  window_min: number;
  minutes: AdminMinute[];
  totals: { admitted: number; rejected: Record<string, number>; input_tokens: number; output_tokens: number } | null;
  users: AdminUserRow[];
  users_total: number;
}
