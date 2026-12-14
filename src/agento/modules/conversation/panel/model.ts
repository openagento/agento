import type { StreamEvent } from "@agento/api";
import type { JobState, RiskKey } from "@agento/ui";

/** `channel` is "panel" or the job source of a channel thread (read-only, admins only). */
export interface Thread {
  id: number; agent_view_id: number | null; title: string | null; status: string; created_at: string | null;
  updated_at: string | null; channel: string; external_ref: string | null; last_activity_at: string | null; live: boolean;
  /** The owner pinned it to the top of their rail. A channel thread with no owner, never. */
  pinned?: boolean;
  /** The caller's own thread. False: a channel thread the caller reads as a linked requester or by share. */
  owned?: boolean;
}

/** Without `run_details` a row carries only the first five fields (B8). */
export interface RunRow {
  execution_id: string; attempt: number; status: string; started_at: string | null; finished_at: string | null;
  job_id?: number; type?: string; harness?: string | null; provider?: string | null; credential?: string | null;
  model?: string | null; agent_view?: string | null;
  /** Who asked for the run: the linked user's username, else the channel's display name. Every reader. */
  requester?: string | null;
  input_tokens?: number | null; output_tokens?: number | null;
  /** The admin role only: the run's lethal-trifecta assessment, frozen at its start. `null` for a
   *  run older than the assessment. */
  tool_risk?: ToolRisk | null;
}

/** `trifecta`: `"possible"` when a tool that may decline at run time completes it. `coverage` is
 *  `incomplete` while `direct` is `pending` (the run's own MCP servers are not checked yet). */
export interface ToolRisk {
  v: 1; trifecta: boolean | "possible";
  tool_coverage: "complete" | "incomplete" | "error"; coverage: "complete" | "incomplete" | "error";
  direct: "pending" | "recorded"; categories: Partial<Record<RiskKey, string[]>>;
  uncovered: string[]; notes: string[];
}

/** A sub-agent job of the thread (`ThreadDetail.jobs`): every reader gets these four fields. */
export interface SubJob { id: number; parent_job_id: number | null; depth: number; status: string }

/** One node of the rail's tree: a sub-agent job and the jobs it started. */
export interface JobNode { job: SubJob; children: JobNode[] }

/** The thread's sub-agent jobs as a tree, oldest first (`jobs` comes newest first). A child
 *  whose parent is not loaded (a depth-0 turn, or past the newest 50) is a root.
 *  ponytail: the newest `MAX_RUNS` (50) jobs only; a bigger fan-out loses its oldest jobs. */
export function jobTree(jobs: SubJob[]): JobNode[] {
  const nodes = new Map(jobs.map((j) => [j.id, { job: j, children: [] as JobNode[] }]));
  const roots: JobNode[] = [];
  for (const n of [...nodes.values()].reverse()) {
    (n.job.parent_job_id !== null ? nodes.get(n.job.parent_job_id)?.children ?? roots : roots).push(n);
  }
  return roots;
}

/** The newest runs come first. `run_details`: the reader holds `conversation.run_details`. */
export interface ThreadDetail extends Thread {
  runs: RunRow[]; run_details?: boolean;
  /** The thread's newest 50 sub-agent jobs, newest first. */
  jobs: SubJob[];
  /** Channel threads only: the reader holds `conversation.channel_write`. */
  channel_write?: boolean;
  /** The thread has an open top-level turn that Stop can end. */
  stoppable?: boolean;
}

/** Events oldest first. */
export interface TimelinePage { events: StreamEvent[]; has_older: boolean; newest_id: number | null }

export interface Message {
  id: number; role: "user" | "assistant"; content: string; client_message_id: string | null;
  job_id: number | null; job_state: "pending" | "published" | "terminal" | null; created_at: string | null;
  blocked: boolean; blocked_reason: "paused" | "paused_unrecoverable" | null;
  /** The turn was stopped from the panel: it ended without an answer, on purpose. */
  stopped?: boolean;
  /** The names of the files this message carried. A message may be files and no text. */
  attachments?: string[];
  /** The username of who posted it; null for an answer or a user that is gone. */
  author?: string | null;
}

export const RUN_POLL_MS = 10_000;
export const IDLE_POLL_MS = 30_000;

/** A user turn whose job is not terminal: a run is in flight (or waiting to start). */
export const inFlight = (rows: Message[] | undefined) =>
  (rows ?? []).some((m) => m.role === "user" && m.job_state !== null && m.job_state !== "terminal");

/** The card state of a user turn. There is no job.succeeded event (PRD E8 §12): a
 *  terminal turn followed by an assistant message succeeded, one without did not. */
export function turnState(rows: Message[], index: number, streaming: boolean): JobState | null {
  const m = rows[index];
  if (m.role !== "user" || m.job_state === null) return null;
  if (m.blocked) return "blocked";
  if (m.job_state === "pending") return "pending";
  if (m.job_state === "published") return streaming ? "running" : "published";
  const next = rows.slice(index + 1);
  const end = next.findIndex((r) => r.role === "user");
  const answered = (end === -1 ? next : next.slice(0, end)).some((r) => r.role === "assistant");
  return answered ? "succeeded" : "failed";
}

export const DAY_GROUPS = ["Today", "Yesterday", "Previous 7 days", "Older"] as const;

/** The list group of a thread's last activity, by the reader's local calendar day. */
export function dayGroup(iso: string | null, now = new Date()): (typeof DAY_GROUPS)[number] {
  if (!iso) return "Older";
  const start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const day = (n: number) => new Date(start.getFullYear(), start.getMonth(), start.getDate() - n).getTime();
  const t = Date.parse(iso);
  return t >= day(0) ? "Today" : t >= day(1) ? "Yesterday" : t >= day(7) ? "Previous 7 days" : "Older";
}
