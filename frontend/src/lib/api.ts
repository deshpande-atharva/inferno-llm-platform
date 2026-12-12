/**
 * Typed client for the gateway. Every call:
 *  - sends the current bearer (JWT or API key) from AuthClient;
 *  - on 401 refreshes ONCE and retries; still 401 -> GatewayError("unauthorized");
 *  - turns every non-2xx into a GatewayError (lib/errors.ts) and fetch
 *    failures into GatewayError("network"); an abort stays an AbortError;
 *  - reports x-ratelimit-* headers (any status) to onUsage, for the meter.
 */

import type { AuthClient } from "./auth";
import { GatewayError, errorFromResponse, isAbort, networkError } from "./errors";
import type { AdminStats, Conversation, ConversationDetail, Me } from "./types";
import { type Usage, usageFromHeaders } from "./usage";

export class ApiClient {
  onUsage: (u: Usage) => void = () => {};

  constructor(
    private readonly auth: Pick<AuthClient, "getToken" | "forceRefresh">,
    private readonly base = "",
    private readonly fetchImpl: typeof fetch = (...a) => fetch(...a),
  ) {}

  /** The raw Response (2xx only). Streaming callers read the body themselves. */
  async call(path: string, init: RequestInit = {}): Promise<Response> {
    let token = await this.auth.getToken();
    if (!token) throw new GatewayError({ kind: "unauthorized", status: 401, code: "no_session" });
    let resp = await this.send(path, init, token);
    if (resp.status === 401) {
      token = await this.auth.forceRefresh();
      if (!token) throw await errorFromResponse(resp);
      resp = await this.send(path, init, token);
    }
    const usage = usageFromHeaders(resp.headers);
    if (usage) this.onUsage(usage);
    if (!resp.ok) throw await errorFromResponse(resp);
    return resp;
  }

  private async send(path: string, init: RequestInit, token: string): Promise<Response> {
    const headers = new Headers(init.headers);
    headers.set("Authorization", `Bearer ${token}`);
    if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
    try {
      return await this.fetchImpl(this.base + path, { ...init, headers });
    } catch (e) {
      if (isAbort(e)) throw e;
      throw networkError(e);
    }
  }

  private async json<T>(path: string, init?: RequestInit): Promise<T> {
    return (await (await this.call(path, init)).json()) as T;
  }

  me(): Promise<Me> {
    return this.json<Me>("/v1/me");
  }

  async listConversations(limit = 100): Promise<Conversation[]> {
    return (await this.json<{ conversations: Conversation[] }>(`/v1/conversations?limit=${limit}`)).conversations;
  }

  getConversation(id: string): Promise<ConversationDetail> {
    return this.json<ConversationDetail>(`/v1/conversations/${encodeURIComponent(id)}`);
  }

  createConversation(title = ""): Promise<Conversation> {
    return this.json<Conversation>("/v1/conversations", { method: "POST", body: JSON.stringify({ title }) });
  }

  renameConversation(id: string, title: string): Promise<Conversation> {
    return this.json<Conversation>(`/v1/conversations/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    });
  }

  async deleteConversation(id: string): Promise<void> {
    await this.call(`/v1/conversations/${encodeURIComponent(id)}`, { method: "DELETE" });
  }

  adminStats(): Promise<AdminStats> {
    return this.json<AdminStats>("/v1/admin/stats");
  }
}
