# ADR-0083: Studio operator-command protocol

- **Status**: Proposed; Amendment 1 (2026-11-29) Accepted
- **Kind**: Aspirational
- **Area**: studio
- **Date**: 2026-07-09
- **Relations**: supersedes v0-0067; extends ADR-0076, ADR-0078, and ADR-0080

## Amendment 1 (2026-11-29): image attachments on a turn (D9)

**Status**: Accepted (2026-11-29). The base record, D1 to D8, remains Proposed. D9 work that
touches only the upload and attachment records may be built now; work that needs D1's durable
conversation records waits for the base to be accepted.

**Context.** A user wants to attach or paste an image into an operator conversation and ask about
it. At `672666d46319930994bddf156bf855170154ecef` no part of the path carries one. A turn request
holds one instruction string of at most 32 KiB
(`apps/studio/backend/src/lionagi_studio/operator/types.py::OperatorTurnRequest`). The engine
compiles the turn and its context into a single string for `branch.run`. The catalog rows carry an
id, a label, a provider and efforts, and nothing about image input
(`apps/studio/backend/src/lionagi_studio/operator/catalog.py::catalog_entries`). The three
catalog providers differ:

- `claude_code`: the native interface accepts a streamed user message with inline base64 image
  blocks over `--input-format stream-json` on stdin. The LionAGI adapter turns structured content
  into a JSON string and, in stream-json mode, keeps the prompt in argv and sends no structured
  stdin (`lionhub/src/lionhub/providers/anthropic/claude_code.py`). This amendment admits JPEG,
  PNG, GIF and WebP. It cites no provider document for the formats, a per-image size or an edge
  length, so the limits below are Studio's defaults, and a provider may refuse an image that
  passes them.
- `codex`: `codex exec -i` takes local file paths. The LionAGI adapter already accepts
  `images: list[str]`, requires each path to resolve inside the run's workspace, and emits one
  `-i` per image (`lionhub/src/lionhub/providers/openai/codex.py`). Whether a model accepts
  images is a property of the model: some Codex models are text-only.
- `gemini_code`: headless `agy -p` documents a prompt string and, on stdin, text blocks. No
  image input for print mode is documented (`lionhub/src/lionhub/providers/google/gemini_code.py`).

The coordinator validates an explicit selection before it saves the turn, but resolves the
effective provider and model from the conversation's pin and the daemon default only when the turn
runs (`apps/studio/backend/src/lionagi_studio/operator/coordinator.py::OperatorCoordinator.submit`,
`apps/studio/backend/src/lionagi_studio/operator/coordinator.py::OperatorCoordinator._run_turn`).
A check of the request's model field alone would miss the pair that actually runs when the model
is omitted.

### D9 — Images are uploaded separately and attached to one turn by id

**Upload, retrieval and deletion.** Three authenticated routes join D6's command routes:

```text
POST   /api/operator/conversations/{id}/attachments                    body: the image bytes
GET    /api/operator/conversations/{id}/attachments/{attachment_id}    returns the bytes
DELETE /api/operator/conversations/{id}/attachments/{attachment_id}
```

```typescript
export interface OperatorAttachment {
  id: string;            // random, unique; never derived from the content
  sha256: string;        // of the uploaded bytes
  bytes: number;         // raw byte count of the upload
  mediaType: "image/png" | "image/jpeg" | "image/gif" | "image/webp";
  width: number;
  height: number;
  createdAt: string;
}
```

- The upload body is read in chunks and refused with `validation` and
  `details.reason = "image_bytes_exceeded"` as soon as it passes the raw-byte limit below. It is
  never buffered whole before that check.
- The server decides the media type and the width and height by parsing the image header, never
  from the request's content type or a file name. Bytes whose header is not one of the four
  formats are refused with `validation`. An image past the edge limit below on either side is
  refused with `validation` and `details.reason = "image_dimensions_exceeded"`, decided from the
  header before any pixel data is decoded, so no pixel buffer is allocated for a refused image.
  Admission needs no full decode; an image whose pixel data is damaged is refused by the
  provider when the turn runs, and the turn fails with that provider error.
- Bytes are stored and sent as received, image metadata such as EXIF included. Studio does not
  strip it, and the client says so where it offers upload.
- An attachment belongs to the conversation it was uploaded to. A request naming an id that does
  not exist, was deleted, or belongs to another conversation gets the same `not_found` answer, so
  a caller cannot learn whether another conversation holds that id.
- `GET` serves the bytes to the client for display only, with `Content-Type` from the stored
  `mediaType`, `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`. No URL to it is
  ever handed to a model or a provider.
- `DELETE` removes the bytes. Deleting an attachment that the conversation's active turn names is
  refused with `conflict` until that turn ends. A turn is the active turn from its admission on,
  because D1 sets `active_request_id` by compare-and-set in the admitting transaction, so a turn
  that is admitted but not yet running is covered.
- An upload that no turn has named within 24 hours of its row's `createdAt` is deleted.
  Deleting a conversation follows D1's two stages: once it is marked deleted its attachments
  answer `not_found`, and the purge removes their rows and then the conversation's directory.

**Storage.** The record is a StateDB row and the bytes are a file, following the split ADR-0077 D5
keeps for artifacts:

- The row holds the attachment id, the conversation id, `sha256`, `bytes`, `mediaType`, `width`,
  `height`, `createdAt`, the time a turn first named it, and the file's path relative to the
  attachments root. It lives in a table of its own whose schema version is allocated by the change
  that adds it. No image bytes are stored in StateDB.
- The attachments root is `LIONAGI_HOME / "operator-attachments"`, with one directory per
  conversation and one file per attachment, named by the attachment id. Every path component is
  generated by the server; nothing from a request or a file name enters a path. Directories are
  created with mode `0700` and files with mode `0600`.
- Upload writes the bytes to a temporary file in the conversation's directory, flushes it,
  renames it to its final name, and only then inserts the row. Deletion removes the row in its
  transaction and then unlinks the file. A crash between the two steps leaves a file with no row;
  the 24-hour sweep also removes any file under the root that no row names and whose modification
  time is more than 24 hours old.
- Reading resolves the stored relative path under the root by opening each component relative to
  the directory above it without following a symbolic link, so no ancestor can redirect the read,
  and treats a path outside the root, a missing file or a size different from `bytes` as a
  missing attachment: `not_found` on `GET` and at admission.
- Before delivery the coordinator reads each named file and checks its `sha256` against the row.
  A mismatch fails the turn with `service_failure` and `details.reason = "attachment_digest_mismatch"`,
  and no image is sent. A named row or file that is missing, unreadable, outside the root or of a
  size different from `bytes` at that point fails the turn with `service_failure` and
  `details.reason = "attachment_unavailable"`, and no image is sent. That is also what a turn gets
  when its conversation is marked deleted while the turn is active and before delivery; an image
  already handed to the provider is covered by what deletion promises, below.
- A copy, backup or vacuum of `state.db` carries no image bytes. A backup of `LIONAGI_HOME`
  carries both the rows and the files.

**Limits.** These are initial budgets, like D7's, and each has a reason. They are Studio's
defaults, not provider limits: a provider may refuse an image below them, and the turn then fails
with that provider's error, as a turn with damaged pixel data does.

| Limit | Value | Why |
|-------|-------|-----|
| Raw bytes per image | 3,750,000 (default) | Base64 of this size is at most 5,000,000 bytes (`4 × ceil(raw / 3)`). |
| Width and height | 8,000 px each (default) | Bounds the edge checked from the header before any decode. |
| Images per turn | 4 | Bounds one provider request at 20 MB of encoded image data. |
| Stored attachments per conversation | 50, and 100,000,000 raw bytes | Bounds the disk one conversation can fill under the attachments root; an upload past either is refused with `validation`. |

The 32 KiB instruction cap and D7's 128 KiB context cap are unchanged and do not count image
bytes.

**Turn request.** `OperatorTurnRequest` gains one field:

```python
attachments: list[str] = Field(default_factory=list, max_length=4)  # attachment ids, unique
```

A turn with an empty list behaves as it does today. A list that names one id twice is refused with
`validation`; ids are not de-duplicated silently.

**Admission.** A turn that names attachments is checked inside the transaction that already
checks `expected_last_sequence` and the active turn, before a turn record is inserted, a sequence
number is allocated, the pin changes, or a task is scheduled:

- The coordinator resolves the effective provider and model the turn will run with: the request's
  selection, else the conversation's pin, else the daemon default.
- That model's catalog row must declare image input (below). If it does not, the request is
  refused with `validation` and `details.reason = "image_input_unsupported"`, naming the provider
  and model. Nothing is written.
- Every named id must belong to the conversation and still hold its bytes. Otherwise the request
  is refused with `not_found` and nothing is written.
- The checked provider and model are stored on the turn, and the turn runs with that pair, not with
  a pair resolved again later.

**Catalog.** Each catalog row gains `imageInput: boolean`, false by default. A row is set true only
when that provider and model pass the qualification test below, so the flag is per model, never per
provider. `gemini_code` rows stay false until a documented print-mode image input exists and
qualifies.

**Delivery.** Only the images named on the current turn are sent.

- `claude_code`: the adapter sends the current turn as one stream-json user message on stdin, with
  the instruction as a text block and each image as an inline base64 block. The request-scoped
  tools and permissions are the same as for a text turn.
- `codex`: for each image the coordinator writes a file with mode `0600` into a directory with
  mode `0700` created for this turn inside the run's workspace, passes its path through `images`,
  and removes the directory when the turn ends, whether it succeeds, fails or is cancelled. When
  the daemon restarts, D1's recovery marks each previously running turn failed and also removes
  that turn's image directory, so a crash leaves no copy behind.

**Image content is untrusted input.** Text inside an image can address the model the way an
instruction can. D3's tool boundaries and D4's confirmation apply to an image turn unchanged,
and nothing in an image widens them. The residual risk is that a model follows such text within
those boundaries, as it can with pasted text.

**Context and replay.** Earlier turns' images are never sent again. When D7's compiler includes an
earlier turn, each image on it appears as one line of text:

```text
[image attachment <id>: <mediaType>, <width>x<height>, <bytes> bytes]
```

That line counts against the 128 KiB cap like any other text. The replayed turn frames carry the
same attachment records, so a client can show the images it can still fetch.

**What deletion promises.** Deleting an attachment stops Studio from storing, serving or sending
it. It does not make a provider forget an image it already received: `claude_code` and
`gemini_code` turns resume the provider's own session, which may still hold an earlier image, and an
answer that described the image keeps that description in the transcript. The client says this
where it offers deletion.

**Fork.** A fork copies the attachment lines of the turns it copies, not the attachments. To use an
image in the fork, the user uploads it there.

**Qualification test (per provider and model, before `imageInput` is set true).** An
authenticated temporary conversation and a capture-only adapter that records what it would send
and calls no provider show:

- the native frame or file holds exactly the bytes of the images named on the current turn;
- an earlier image appears only as its attachment line;
- a refused turn writes no turn record, no sequence number and no pin change;
- an id from another conversation, or a deleted one, is answered as `not_found`;
- the per-turn files are gone after success, failure and cancellation;
- the stored file has mode `0600` in a `0700` directory, and `state.db` holds no image bytes;
- a stored file whose digest no longer matches its row fails the turn and sends nothing.

**Failure tests:** `test_image_turn_refused_before_insert_when_model_lacks_image_input`,
`test_image_turn_uses_checked_effective_pair`, `test_foreign_attachment_id_reads_as_not_found`,
`test_earlier_turn_image_replays_as_attachment_line`,
`test_codex_turn_image_files_removed_after_cancel`,
`test_attachment_bytes_stored_as_owner_only_files_outside_statedb`,
`test_conversation_delete_removes_attachment_files`,
`test_orphan_attachment_file_removed_by_sweep`,
`test_attachment_digest_mismatch_fails_turn_without_sending`,
`test_attachment_missing_at_delivery_fails_turn_without_sending`,
`test_upload_past_byte_limit_refused_without_buffering`,
`test_image_past_edge_limit_refused_from_header_before_decode`,
`test_duplicate_attachment_id_refused`,
`test_restart_removes_codex_turn_image_directory`, and
`test_text_turn_unchanged_without_attachments`.

**Alternatives considered.**

- *Bytes in a StateDB table.* The row and its bytes would commit in one transaction, and no file
  could outlive its row. Lost because `state.db` is the shared operational store that every local
  tool opens and that is copied, backed up and vacuumed whole (ADR-0077 D1); up to 100 MB of image
  data per conversation would ride every one of those operations. ADR-0077 rejected inline artifact
  bytes because they can be large; the copy, backup and vacuum cost is this amendment's own
  reason. The orphan file this design can leave is removed by the sweep.
- *Files named by their digest, shared across conversations.* Saves disk when one image is
  uploaded twice. Lost because deletion would need a reference count across conversations, a
  file's name would reveal its content to anyone who can list the directory, and D9 already
  requires ids that are never derived from content.
- *Images inline in the turn request as base64.* One request instead of two. It puts up to 20 MB
  into a request D6 bounds at 32 KiB of instruction, and every retry of the turn re-sends the
  bytes. Lost because an upload that has an id can be checked once and named many times.
- *A provider-wide image flag.* Simpler catalog. Lost because image input differs between models of
  one provider, and a wrong true lets a turn reach a model that cannot read it.
- *A fresh provider session after every image turn*, so the model cannot see an earlier image
  again. It would make deletion stronger, at the cost of the native continuity that `claude_code`
  and `gemini_code` turns have today. DEFERRED: if this becomes a requirement, it is a per-
  conversation setting that starts a new native session and rebuilds context from D7, with its own
  amendment.
- *A signed URL handed to the provider.* No staging file for `codex`. Lost because the routes are
  bearer-authenticated, a URL would have to carry its own credential, and none of the three CLIs is
  documented to fetch one.

## Context

Studio contains a Leo prototype but no persistent browser operator dock. The prototype
proves that a LionAGI `Branch` can use read tools, emit declarative UI commands, and return
mutation proposals without directly writing Studio state. It does not provide restart
survival, replay cursors, confirmation acknowledgements, durable audit, or a frontend
protocol.

This aspirational ADR answers eight concrete problems.

**P1 — In-memory conversations disappear and evict silently.** The prototype retains at
most 50 `LeoSession` objects, expires them after two idle hours, lazily evicts on access,
and loses every Branch/history on daemon restart (`apps/studio/backend/src/lionagi_studio/services/leo.py`).

**P2 — Current frames are endpoint-local dictionaries, not a versioned protocol.** A turn
emits `ui_command`, `proposed_action`, `text`, `error`, and `done` frames but has no
conversation/request/sequence envelope and no replay cursor (`leo.py`).

**P3 — Destination strings already drift from the shell.** The prototype accepts
`mission`, `fleet`, `designer`, `library`, `schedules`, and `system`, while the checked-in
rail does not expose Designer and the accepted ADR-0080 registry includes History. Copying
route vocabularies lets the model target nonexistent or retired spaces.

**P4 — Proposed mutation is not the same as confirmed execution.** Existing mutation tools
return endpoint strings and parameters for the browser to call. There is no target refresh,
risk class, expiry, idempotency, application-command type, or durable proof that the
operator confirmed the exact command.

**P5 — Emitting a UI command does not mean the client applied it.** Navigation, selection,
form prefill, and theme changes can be rejected by route validation, stale context, or a
disconnected browser. The backend currently has no acknowledgement path.

**P6 — Long-lived auth must not leak into URLs.** The default fetch-based SSE transport can
attach the bearer header, but future browser transports must not solve auth by placing the
daemon secret in a query string.

**P7 — Failure and restart semantics must be machine-readable.** Auth, validation,
conflict, stale context, denial, rate limit, model failure, service failure, cancellation,
and replay gaps require stable codes. A string-only error cannot support safe client
recovery.

**P8 — Mutations require an audit record, including failure to record one.** Read-only
explanation may degrade when optional observability is absent, but executing a state change
without durable proposal/confirmation/result evidence breaks the safety boundary.

### Existing prototype contract (source, not the target)

The current HTTP surface is:

```python
class _MessageBody(BaseModel):
    content: str

POST /api/leo/sessions
  -> {"id": "<uuid4>"}

POST /api/leo/sessions/{session_id}/messages
  body: {"content": "..."}
  -> text/event-stream
```

One session has `id`, lazily-created `branch`, `created_at`, `last_used_at`, and an
`asyncio.Lock`. Missing/expired ids return 404; a concurrent turn returns 409. The model
error path emits `{"type":"error","detail":...}` followed by `done`. A successful turn
emits any new-turn UI/proposal outputs, then `text`, then `done`. The lock is released when
the response generator is consumed or aborted.

Read tools call run, invocation, session, playbook, schedule, and doctor services. UI tools
return:

```json
{"ui_command":{"kind":"navigate","space":"fleet","params":{"status":"failed"}}}
{"ui_command":{"kind":"prefill_schedule","space":"schedules","params":{"name":"...","cron":"...","prompt":"...","desc":"..."}}}
```

Mutation tools only propose:

```json
{
  "proposed_action": {
    "kind": "launch_playbook | create_playbook | run_maintenance",
    "params": {},
    "description": "human text",
    "endpoint": "POST /api/..."
  }
}
```

The 50-session and two-hour bounds prevent unbounded process memory; the source records no
measurement selecting those exact numbers. They are prototype behavior, not retained target
limits.

| Concern | Decision |
|---|---|
| Persistence and concurrency | D1: Persist conversations, turns, frames, proposals, effects, and cursors in StateDB with one active turn per conversation. |
| Frame protocol | D2: Use a version-1 envelope with conversation-wide monotonic sequence and typed payloads. |
| Destinations and tools | D3: Generate destinations from ADR-0080 and expose tools as typed ADR-0078 application adapters. |
| Proposal and confirmation | D4: Execute risky commands only through expiring, refreshed, idempotent, durably audited proposals. |
| Client effects | D5: Require typed validation and acknowledgement before an emitted UI-command effect is considered applied. |
| Transport and auth | D6: Use HTTP submit/cancel/ack plus authenticated fetch SSE; allow tickets only as short-lived one-use credentials. |
| Replay, errors, and context | D7: Persist frames before delivery, replay by durable cursor, bound model context, and publish stable error codes. |
| Degraded operation | D8: Fail closed when mutation audit is unavailable while allowing visibly degraded read-only explanation. |

Out of scope:

- Replacing ordinary cockpit navigation or control; the dock is optional assistance, not a
  dependency for core operation.
- Giving the model arbitrary URLs, shell strings, SQL, filesystem paths, or raw endpoint
  invocation.
- Selecting WebSocket without a demonstrated concurrent bidirectional requirement and a
  later transport decision.
- Defining the six-space IA or application commands; ADR-0080 and ADR-0078 own them.
- Persisting a LionAGI runtime Session row as the conversation. Operator conversations are a
  distinct product record with different retention and control semantics.

## Decision

### D1 — Durable StateDB records and one active turn per conversation

The target tables are owned by StateDB schema/migrations:

```sql
CREATE TABLE studio_operator_conversations (
  id                 TEXT PRIMARY KEY,
  project            TEXT,
  title              TEXT,
  description        TEXT,
  status             TEXT NOT NULL DEFAULT 'active'
                     CHECK(status IN ('active', 'archived', 'deleted')),
  next_sequence      INTEGER NOT NULL DEFAULT 1,
  active_request_id  TEXT,
  created_at         REAL NOT NULL,
  updated_at         REAL NOT NULL,
  archived_at        REAL,
  deleted_at         REAL
);

CREATE TABLE studio_operator_turns (
  request_id         TEXT PRIMARY KEY,
  conversation_id   TEXT NOT NULL REFERENCES studio_operator_conversations(id),
  instruction        TEXT NOT NULL,
  context_json       JSON NOT NULL,
  context_hash       TEXT NOT NULL,
  status             TEXT NOT NULL
                     CHECK(status IN ('queued', 'running', 'awaiting_confirmation',
                                      'completed', 'failed', 'cancelled')),
  error_code         TEXT,
  created_at         REAL NOT NULL,
  started_at         REAL,
  ended_at           REAL,
  cancel_requested_at REAL
);

CREATE TABLE studio_operator_frames (
  conversation_id   TEXT NOT NULL REFERENCES studio_operator_conversations(id),
  sequence           INTEGER NOT NULL,
  request_id         TEXT NOT NULL REFERENCES studio_operator_turns(request_id),
  frame_type         TEXT NOT NULL,
  payload_json       JSON NOT NULL,
  created_at         REAL NOT NULL,
  PRIMARY KEY(conversation_id, sequence)
);

CREATE INDEX idx_operator_frames_request
  ON studio_operator_frames(request_id, sequence);

CREATE TABLE studio_operator_proposals (
  id                 TEXT PRIMARY KEY,
  conversation_id   TEXT NOT NULL REFERENCES studio_operator_conversations(id),
  request_id         TEXT NOT NULL REFERENCES studio_operator_turns(request_id),
  command_type       TEXT NOT NULL,
  command_json       JSON NOT NULL,
  target_version     TEXT,
  risk               TEXT NOT NULL CHECK(risk IN ('mutate', 'execute', 'admin')),
  summary            TEXT NOT NULL,
  idempotency_key    TEXT NOT NULL UNIQUE,
  status             TEXT NOT NULL
                     CHECK(status IN ('pending', 'confirmed', 'executing', 'succeeded',
                                      'failed', 'expired', 'cancelled', 'conflict')),
  expires_at         REAL NOT NULL,
  confirmed_at       REAL,
  completed_at       REAL,
  result_json        JSON,
  error_code         TEXT,
  created_at         REAL NOT NULL
);

CREATE TABLE studio_operator_effects (
  id                 TEXT PRIMARY KEY,
  conversation_id   TEXT NOT NULL REFERENCES studio_operator_conversations(id),
  request_id         TEXT NOT NULL REFERENCES studio_operator_turns(request_id),
  effect_type        TEXT NOT NULL,
  effect_json        JSON NOT NULL,
  status             TEXT NOT NULL DEFAULT 'pending'
                     CHECK(status IN ('pending', 'applied', 'rejected', 'expired')),
  emitted_at         REAL NOT NULL,
  acknowledged_at    REAL,
  rejection_code     TEXT
);
```

Exact persistence semantics:

- Conversation ids, request ids, proposal ids, and effect ids are UUID strings.
- `description` is nullable presentation metadata. Reads and lists return it; updates
  preserve an omitted field, and null or an empty stripped description clears it.
  Description-only updates preserve the title. Descriptions are stripped and limited
  to 2000 characters; Unicode categories Cf, Zl, and Zp are rejected, as are Cc
  characters other than newline and tab. Forks copy the description and retain it
  independently of later edits to either conversation.
- `sequence` is monotonic across the whole conversation, not reset per request. A single
  StateDB transaction increments `next_sequence` and inserts each frame, preventing
  duplicates during concurrent delivery.
- At most one turn is queued/running/awaiting confirmation per conversation.
  `active_request_id` is set with a compare-and-set; a second submission returns conflict.
- Different conversations may run concurrently subject to provider/application capacity.
- Conversation rows are not automatically expired. They remain until explicit archive or
  deletion, avoiding another silent two-hour loss contract.
- Archive makes a conversation read-only and replayable. Delete is two-stage: mark deleted,
  then an explicit maintenance policy may purge dependent rows after the documented
  recovery window.
- Daemon restart reloads rows and marks a previously `running` turn failed with
  `service_restarted` unless its provider adapter has a durable resume handle. It appends
  `error` and `done` frames; it does not pretend the turn completed.
- StateDB absence or migration failure makes the operator protocol unavailable. It does not
  fall back to ephemeral sessions under the same API.

Why this way: a durable conversation needs different identity, retention, and replay from a
runtime execution Session. Explicit deletion is more predictable than silent LRU/idle
eviction.

### D2 — Version-1 typed frame envelope

The target Python contract is:

```python
OperatorFrameType = Literal[
    "text", "tool_call", "tool_result", "ui_command", "proposal",
    "confirmation", "error", "truncation", "done"
]

class OperatorFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal[1] = 1
    conversation_id: UUID
    request_id: UUID
    sequence: int = Field(ge=1)
    type: OperatorFrameType
    payload: TextPayload | ToolCallPayload | ToolResultPayload | UiCommandPayload | \
             ProposalPayload | ConfirmationPayload | ErrorPayload | TruncationPayload | DonePayload
    created_at: float
```

Wire JSON uses camelCase for the three id/sequence fields as in the original skeleton:

```typescript
export interface OperatorFrame<T extends OperatorPayload = OperatorPayload> {
  version: 1;
  conversationId: string;
  requestId: string;
  sequence: number;
  type:
    | "text" | "tool_call" | "tool_result" | "ui_command"
    | "proposal" | "confirmation" | "error" | "truncation" | "done";
  payload: T;
  createdAt: number;
}
```

The payload discriminants are exact:

```typescript
type TextPayload = {
  content: string; format: "plain" | "markdown"; truncation?: PayloadTruncation;
};
type ToolCallPayload = {
  callId: string; tool: string; arguments: Record<string, unknown>; mode: "read" | "draft";
  truncation?: PayloadTruncation;
};
type ToolResultPayload = {
  callId: string; ok: boolean; result?: unknown; error?: ProtocolError;
  truncation?: PayloadTruncation;
};
type UiCommandPayload = { effect: UiEffect };
type ProposalPayload = { proposal: CommandProposal };
type ConfirmationPayload = {
  proposalId: string; state: "required" | "confirmed" | "expired" | "executed";
  truncation?: PayloadTruncation;
};
type ErrorPayload = { error: ProtocolError; truncation?: PayloadTruncation };
type PayloadTruncation = {
  reason: "frame_payload_bytes";
  limitBytes: number;
  originalBytes: number;
  storedBytes: number;
  elidedFieldCount?: number;
  elidedFields?: string[];
};
type TruncationPayload = {
  reason: "frames_per_turn" | "turn_payload_bytes";
  final: boolean;
  limits: {
    maxFramesPerTurn: number; maxTurnPayloadBytes: number; maxFramePayloadBytes: number;
  };
  elidedFrames: number;
  elidedBytes: number;
  elidedFrameTypes: Record<string, number>;
  firstElidedAt: number;
  lastElidedAt: number;
  message: string;
};
type DonePayload = {
  outcome: "completed" | "failed" | "cancelled";
  lastSequence: number;
};
```

Exact frame semantics:

- A frame is inserted durably before it is yielded to any stream.
- A frame is immutable once written: no path changes a stored frame's type, payload, or
  sequence. A later fact about a turn is a new frame with the next sequence.
- `truncation` frames are written only by the D7 retention rule.
- A payload that D7's per-frame limit shortened carries `truncation: PayloadTruncation`,
  naming the limit and the original size. Its long strings are cut; when its structure alone
  is over the limit, the stored payload holds only `truncation`, and `elidedFields` names up
  to 32 of the dropped fields. Such a payload lacks its frame type's required fields, so a
  client reads it by `truncation` alone and shows the frame's content as shortened.
- A `proposal` frame is never shortened. A proposal whose payload is over the per-frame
  limit is refused, and D7's rule for a refused `proposal` frame applies, so a user is never
  asked to confirm a proposal whose full content no client can show.
- Stream delivery is ordered by `sequence`; reconnect may redeliver a frame after the
  client's cursor. Clients deduplicate by `(conversationId, sequence)`.
- Every accepted request ends in exactly one durable `done` frame, including cancellation,
  validation failure after acceptance, provider failure, and restart recovery.
- Submission errors that prevent creation of a turn use an ordinary HTTP application error
  and have no request/frame sequence.
- `error` may be followed only by diagnostic frames and the terminal `done`; it does not
  imply the stream transport itself failed.
- Unknown version or frame type is a protocol error. Clients do not best-effort execute
  unknown UI commands or proposals.
- Text may stream in multiple frames. Concatenation order is sequence order; frame
  boundaries are not semantic paragraphs.

### D3 — Router-derived destinations and application-service tools

The cockpit command schema is generated from ADR-0080's typed registry:

```python
class NavigateEffect(BaseModel):
    kind: Literal["navigate"] = "navigate"
    space: Literal["mission", "designer", "library", "history", "schedules", "system"]
    params: dict[str, str | int | bool | list[str]] = Field(default_factory=dict)

class SelectEffect(BaseModel):
    kind: Literal["select"] = "select"
    space: Literal["mission", "designer", "library", "history", "schedules"]
    selection: dict[str, str]

class PrefillEffect(BaseModel):
    kind: Literal["prefill"] = "prefill"
    form: Literal["schedule", "workflow", "playbook"]
    values: dict[str, JsonValue]

class ThemeEffect(BaseModel):
    kind: Literal["theme"] = "theme"
    theme: Literal["light", "dark"]

UiEffect = NavigateEffect | SelectEffect | PrefillEffect | ThemeEffect
```

Fleet is represented as `space="mission"` with a validated sub-view/search parameter; it is
not a seventh space. Every param is validated by the destination route schema before the
effect is emitted and again by the client before application.

Tools are registered by stable id with an execution class:

```python
class OperatorToolSpec(BaseModel):
    id: str
    title: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    execution_class: Literal["read", "navigate", "draft", "mutate", "execute", "admin"]
    application_operation: str
```

Exact semantics:

- Read, navigate, and draft tools may execute during the turn. Read tools call ADR-0078
  application queries; UI navigation and prefill effects require client acknowledgement.
- Mutate, execute, and admin tools for application resources create D4 proposals.
- `update_conversation` may update presentation metadata for the authenticated turn's own
  conversation. An explicitly different conversation id, a finished turn, or a mismatched
  active request is refused before a row or effect is written. The tool's optional title
  is stripped, contains 1 to 512 characters when supplied, and rejects Unicode categories
  Cc, Cf, Zl, and Zp. Its omission preserves the title. The REST title policy remains
  unchanged.
- No tool spec contains a raw URL, shell command, SQL statement, or file path for the model
  to choose.
- Tool input/output is Pydantic-validated with `extra="forbid"`.
- Unknown tool ids and invalid inputs emit stable validation errors; the model does not get
  a permissive arbitrary-call fallback.
- Tool results include a bounded, redacted application projection. Secrets and full host
  paths are not inserted into conversation frames.
- The model provider and model remain configurable, but provider unavailability cannot
  disable ordinary cockpit operation.

### D4 — Expiring, refreshed, idempotent, audited proposals

The proposal and confirmation contracts are:

```python
class CommandProposal(BaseModel):
    id: UUID
    command: StudioApplicationCommand
    risk: Literal["mutate", "execute", "admin"]
    summary: str
    target: ResourceVersion | None
    idempotency_key: UUID
    expires_at: float

class ConfirmProposalRequest(BaseModel):
    expected_command_hash: str
    expected_target_version: str | None = None

class ProposalResult(BaseModel):
    proposal_id: UUID
    status: Literal["succeeded", "failed", "conflict", "expired"]
    result: dict[str, JsonValue] | None = None
    error: ProtocolError | None = None
```

Exact semantics:

1. Model tool output is validated as an endpoint-independent ADR-0078 application command.
2. The coordinator computes a canonical JSON hash, stores proposal/target/risk/summary,
   allocates an idempotency key, and sets expiry to 10 minutes after creation.
3. The client renders the exact command summary and risk, then confirms by proposal id plus
   expected command hash and target version.
4. Confirmation re-reads the proposal and target. Hash mismatch, changed target, expired
   proposal, archived conversation, or non-pending status prevents execution.
5. In one StateDB transaction, pending becomes confirmed/executing and a durable audit event
   is appended before the application command is called.
6. Repeated confirmation with the same idempotency key returns the stored terminal result or
   current executing state; it never executes twice.
7. The application result/failure and final proposal status are persisted, then emitted as
   confirmation/tool-result frames.

Ten minutes bounds staleness while allowing a human to inspect the proposal. It is a
conservative initial safety value, not a measured optimum; changing it is a protocol/config
decision and must remain visible in the proposal.

Proposal cancellation and expiry are terminal. They do not mutate state. A new model turn
must create a new proposal with a new hash and idempotency key.

### D5 — Declarative effects require client acknowledgement

An own-conversation metadata update is applied by the server. The conversation change
and the `conversation_updated` effect row with status `applied` persist together in
the tool's transaction. The tool writes no frame; the provider's native `tool_result`
is the call's only result frame and carries its provider call id. The client re-reads
the conversation and list when that successful result arrives, or when the turn ends
after such a call without a result. A provider failure after the write leaves the
change and applied effect durable. This update requires no browser acknowledgement.
The acknowledgement rules below apply to emitted UI commands.

The acknowledgement endpoint accepts:

```python
class AcknowledgeEffectRequest(BaseModel):
    status: Literal["applied", "rejected"]
    client_route: str | None = None
    rejection_code: Literal[
        "unsupported", "invalid_params", "stale_context", "not_visible", "client_error"
    ] | None = None
```

Exact semantics:

- Emitting `ui_command` inserts a `studio_operator_effects` row and frame with status
  pending. The backend never calls it applied at emission time.
- The client validates the effect against its registry and current context, attempts it, and
  POSTs one acknowledgement.
- `applied` requires the resulting route/selection/theme to match the validated command.
- `rejected` requires a stable rejection code. Optional human detail is diagnostic only.
- A repeated identical acknowledgement is idempotent. A contradictory second
  acknowledgement returns conflict.
- Disconnect leaves the effect pending. Replay shows it again, but the client checks local
  effect id history before applying and then acknowledges, preventing duplicate navigation
  or form overwrite.
- Effects expire when their turn/proposal context is no longer valid. An expired effect is
  not applied on reconnect.
- A turn may finish while an informational navigation effect is pending, but the text must
  say it was requested rather than completed. A workflow requiring effect completion emits
  a confirmation frame only after acknowledgement.

### D6 — HTTP commands and authenticated fetch SSE

The version-1 HTTP surface is:

```text
POST   /api/operator/conversations
GET    /api/operator/conversations/{id}
DELETE /api/operator/conversations/{id}
POST   /api/operator/conversations/{id}/turns
POST   /api/operator/conversations/{id}/requests/{request_id}/cancel
GET    /api/operator/conversations/{id}/stream?after_sequence=N
POST   /api/operator/conversations/{id}/effects/{effect_id}/ack
POST   /api/operator/conversations/{id}/proposals/{proposal_id}/confirm
POST   /api/operator/stream-tickets
```

Turn submission body is:

```python
class OperatorTurnRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=32_768)
    context: OperatorContextSnapshot
    expected_last_sequence: int = Field(ge=0)

class OperatorContextSnapshot(BaseModel):
    project: str | None = None
    space: Literal["mission", "designer", "library", "history", "schedules", "system"]
    route: str
    selection: dict[str, str] | None = None
    filters: dict[str, JsonValue] = Field(default_factory=dict)
```

The 32 KiB instruction cap bounds persistence and prompt abuse while remaining far above an
ordinary operator instruction. It is a conservative initial bound, not a measured optimum.

Exact transport semantics:

- Create/submit/cancel/ack/confirm are ordinary authenticated JSON requests.
- Submit returns HTTP 202 with `{conversationId, requestId, acceptedSequence}`.
- Stream uses fetch SSE with the bearer header and unnamed `data:` JSON frames. The cursor
  is `after_sequence`; frames returned have strictly greater sequence.
- If `after_sequence` is beyond the current tail, the stream waits for new frames. If it is
  older than retained data after an explicit purge, the server emits/returns `replay_gap`
  with the earliest available cursor; it never silently starts later.
- Cancellation is idempotent. Queued work becomes cancelled immediately; running provider
  work receives best-effort cancellation and ultimately emits `done(cancelled)` or a
  failure explaining why cancellation could not stop side effects already completed.
- The default browser uses the bearer header. It does not need a ticket.
- If a transport cannot attach headers, `POST /stream-tickets` returns a random one-use
  credential valid for 60 seconds and scoped to one conversation/cursor. The stored server
  value is hashed; redemption invalidates it; it is never the long-lived bearer token.
- Sixty seconds is a short connection-establishment window chosen to limit URL/log exposure;
  no measurement selects exactly 60 seconds.
- WebSocket is not part of version 1. A later ADR must prove a concurrent bidirectional need
  and specify auth, heartbeat, backpressure, acknowledgement, and replay.

### D7 — Durable replay, bounded context, and stable errors

Conversation replay and model context are separate:

- The client may page every retained frame from StateDB.
- The model receives the current instruction plus the newest complete turns that fit both a
  64-frame and 128-KiB serialized-content cap. System/tool schemas are budgeted separately.
- Frames are added newest-to-oldest by complete turn; the compiler never truncates half a
  tool call/result pair. If one current instruction exceeds the instruction cap it is
  rejected before turn creation.
- The 64-frame/128-KiB limits bound provider input and latency while retaining substantial
  local context. They are conservative initial budgets with no recorded production
  calibration; the persisted full history remains available to the client.
- Context compilation records the included sequence range and hash in the turn's
  `context_json`, making a model answer traceable to its snapshot.

Retention and replay of a turn's frames:

- Each turn retains at most 2,000 frames and 8 MiB of serialized payload, not counting its
  exempt frames listed below, and each frame at most 64 KiB of payload, exempt frames
  included. These are Studio defaults, not provider limits.
- A payload over the per-frame limit is stored shortened, as D2's `truncation` field
  describes, except a `proposal` payload, which is refused as D2 states.
- The first frame a turn cannot retain under its frame or byte limit is not stored and
  takes no sequence; a `truncation` frame with `final: false` is stored in its place, naming
  the limit reached, and its counts cover that one frame. Later refused frames are counted
  and not stored. When such a turn ends, a second `truncation` frame with `final: true`
  carries the turn's totals and is written immediately before `done`.
- A turn's exempt frames are always stored and do not count against the limits, so a turn
  past its limit that then fails still ends with its typed error and `done`. They are its
  `truncation` frames, the `error` and `done` frames its end writes, and the `tool_result`
  frame its end writes, with `ok: false` and error code `service_failure`, for each
  confirmed proposal whose tool returned no result. A turn therefore holds at most two
  `truncation` frames, one `error`, one `done`, and one such `tool_result` for each
  `proposal` frame it retained, each within the per-frame limit, so its stored payload is
  at most 8 MiB plus 64 KiB for each exempt frame.
- When the limits refuse a `proposal` or `ui_command` frame, no proposal or effect row is
  created and the tool call returns an error result to the model, so no pending row exists
  that no client can see. A refused proposal can never be confirmed or executed: the error
  result is its only outcome.
- The stream cursor is D6's `after_sequence` query parameter: the stream sends every
  retained frame whose sequence is greater than it, in sequence order. The stream sends no
  SSE `id` field, so a reconnecting client passes the last sequence it applied as
  `after_sequence`.
- Refused frames take no sequence and stored frames are immutable, so the only source of a
  gap is D1's explicit purge of a deleted conversation's rows. A cursor older than the data
  that purge left gets `replay_gap`, as D6 states.

Stable error codes are:

```typescript
export type OperatorErrorCode =
  | "auth_required"
  | "validation"
  | "not_found"
  | "denied"
  | "conflict"
  | "stale_context"
  | "rate_limited"
  | "model_failure"
  | "store_refused"
  | "provider_unavailable"
  | "service_failure"
  | "service_restarted"
  | "audit_unavailable"
  | "replay_gap"
  | "cancelled"
  | "protocol_version";

export interface ProtocolError {
  code: OperatorErrorCode;
  message: string;
  retryable: boolean;
  retryAfterMs?: number;
  details?: Record<string, unknown>;
}
```

Exact semantics:

- HTTP auth failure occurs before a turn and uses the daemon error response.
- Turn-level validation/model/service failures append typed error plus done frames.
- `provider_unavailable`: the turn's resolved provider cannot be started on this host, found
  before any model call (for the Claude Code provider, its CLI cannot be found). The turn
  ends with `error` and `done`; it is not retryable.
- `store_refused`: StateDB refused a write the turn needs because it is open in ADR-0128
  compatibility mode, or refused the native open that recovery of a partly created run
  makes (a store another application manages, a newer schema, tables this package does not
  create, or a required migration). The turn ends failed; it is not retryable.
- Conflict and stale context are not automatically retried; the client refreshes first.
- Rate limiting, when returned by the configured application/provider gate, includes
  `retryAfterMs`; this ADR standardizes the error contract but does not invent a global
  fixed request quota.
- Provider retry is allowed only when the error says `retryable` and no mutate/execute/admin
  proposal was confirmed as part of that attempt.
- Client reconnect repeats reads by cursor and never repeats turn submission automatically.

### D8 — Mutation audit fails closed; read-only explanation may degrade visibly

The mutation audit reuses StateDB's append-only `admin_events` table with
`action="studio.operator.command"`, `target_id=<proposal id>`, and this exact `details`
payload:

```json
{
  "conversation_id": "uuid",
  "request_id": "uuid",
  "proposal_id": "uuid",
  "command_type": "stable application command id",
  "command_hash": "sha256 hex",
  "target": {"kind": "resource kind", "id": "resource id", "version": "opaque"},
  "risk": "mutate | execute | admin",
  "idempotency_key": "uuid",
  "decision": "confirmed | denied | expired | executed | failed | indeterminate",
  "result": {},
  "error_code": null,
  "confirmed_at": 0.0,
  "completed_at": null
}
```

Under the current single-token local boundary, `admin_events.actor` is the stable value
`"studio_operator"`; the bearer token does not identify an individual and is never stored.
If the daemon later gains a richer principal contract, that boundary may supply a stable
principal id, but it never comes from model output. The audit row is written through StateDB
in the D4 ordering. Events are append-only: confirmation and terminal result are separate
rows with the same `target_id` and idempotency key, preserving the transition trail.

Exact semantics:

- If proposal or audit persistence is unavailable, mutate/execute/admin tools return
  `audit_unavailable`; no application command is invoked.
- The provider permission bridge answers the model provider's own permission prompt for
  native tools, and that prompt has no field for a protocol error. When the bridge cannot
  create or read its proposal it returns `{"behavior": "deny"}` with a message saying the
  permission service is unavailable and that this is not a human denial, marked as a tool
  error. It returns no `ProtocolError` code, and the native tool does not run.
- If the pre-execution audit succeeds but final-result persistence fails, the command result
  is not retried automatically. The proposal remains `executing`/indeterminate and the
  idempotency key blocks duplicate execution until reconciliation determines the outcome.
- Read-only tools may continue when their own data source is available. Frames and dock UI
  show degraded durability/observability; they do not imply the conversation is fully
  persisted when it is not.
- Navigation/draft effects require durable effect/frame persistence. If that persistence is
  unavailable, the model may describe the intended action in text but the backend does not
  emit an untracked effect.
- Ordinary cockpit navigation and typed application commands remain usable without the
  operator dock. Model/provider failure never disables them.

For the target seven-component subgraph—dock, HTTP/SSE adapter, coordinator, tool registry,
application services, conversation store, and audit/effect bridge—with eight intended direct
dependencies, `κ = 8/(7×6) = 0.19`, below 0.3. Direct dock→StateDB or model→endpoint edges
would increase coupling and violate the boundary.

Testability target is `τ ≥ 0.85` using a scripted model, fake application adapters, fake
clock/store, frame-replay tests, restart recovery, effect acknowledgement, stale target,
expiry, idempotency, audit-failure, EOF, and cancellation tests.

## Implementation status (2026-11-29)

This section records what the tree holds against each decision. It changes no decision.

- **D1**: built: conversations, turns, frames, and proposals are StateDB records, with one
  active turn per conversation, and deletion marks a conversation deleted. Not built: the
  purge stage of deletion and its recovery window.
- **D2**: the envelope fields, the per-conversation sequence, insert-before-yield, one
  `done` per accepted request, and the per-frame `truncation` field are built. Not built: an
  `OperatorFrame` model, so `extra="forbid"` and `frozen` are not enforced on the envelope or
  its payloads; the store also writes fields D2 does not declare, `role` on text frames and
  the confirmation state `cancelled` on a denial. Defect: the store rewrites a turn's
  `truncation` frame in place with later counts, which breaks frame immutability; the
  `final` field and the final `truncation` frame are not built.
- **D3**: built: a closed tool table with `extra="forbid"` inputs, typed `navigate` and
  schedule `prefill` effects validated before emission, and `update_conversation`. Not
  built: a schema generated from ADR-0080's registry (the space set and the space/parameter
  rules are written by hand); `navigate` parameters are strings only, against
  `str | int | bool | list[str]`; no tool emits `select` or `theme`, and `prefill` covers the
  schedule form only; no `OperatorToolSpec` or execution class, so the risk of a provider
  permission request is inferred from the tool's name, and no path produces `admin`.
- **D4**: built: the ten-minute expiry; hash, target version, active conversation, and
  pending status checked in one transaction; the audit row and the execution claim written
  in that transaction; a repeated confirmation returning the stored outcome; a playbook
  launch re-reading its target after the claim and ending as `conflict` when it changed. Not
  built: a target re-read for the run-control commands (cancel, resume, rename, pause,
  release pause, steer), which carry no target version and check the run's state inside each
  command.
- **D5**: built.
- **D6**: HTTP commands and the authenticated fetch SSE stream are built. Not built: stream
  tickets, and `replay_gap`, which no path emits because no purge exists yet.
- **D7**: built: the 64-frame and 128-KiB context budget by whole turns, the recorded range
  and hash, the error list, the per-turn retention limits, the terminal `error`, `done`, and
  `tool_result` frames a turn's end writes outside the limits, and the `after_sequence`
  cursor. Not built: the retention limits are constants with no setting that overrides them;
  the terminal `error` payload is not held to the 64 KiB per-frame limit; an `error` frame
  written during a turn, such as the one a denial writes, is checked against the limits and
  can be refused; `ui_command` frames and their effect rows are written without the
  retention check. Defects, each against a rule above that stands: a `proposal` payload over
  the per-frame limit is stored shortened, where D2 refuses it; a refused `proposal` frame
  leaves the pending proposal row created before the frame, where D7 creates none, so the
  tool waits until the ten-minute expiry on a proposal no stream client sees. No route lists
  proposals, so confirming that row takes the proposal id and command hash that only the
  refused frame carried.
- **D8**: built: append-only `admin_events` rows per transition; `audit_unavailable` before
  any command when the confirmation's audit cannot be written; an executed command whose
  result cannot be recorded stays `executing` and is not retried; effects that cannot be
  persisted are not emitted; the permission bridge's denial. Not built: an application tool
  whose proposal cannot be created returns a generic tool error instead of
  `audit_unavailable`; read-only explanation with degraded durability, since turn creation
  needs the store and the dock has no degraded-durability state.
- **D9** (Amendment 1): not built.

## Consequences

- The operator dock becomes durable and replayable rather than an ephemeral daemon demo.
- Typed destinations, tools, proposals, and effects keep model output inside the same
  application and IA boundaries as ordinary UI actions.
- StateDB gains five protocol tables and explicit migration/recovery work. Sequence
  allocation, provider cancellation, and indeterminate audit outcomes add state-machine
  complexity.
- Confirmation is slower than calling a model-authored endpoint directly. That delay buys
  refreshed targets, explicit human intent, audit, and idempotency.
- Clients must acknowledge UI-command effects and persist cursors locally; a simple text-only
  client may ignore those effects but must render them as unapplied.
- Full history remains available to the operator while model context stays bounded.
- Reversing the version-1 envelope after clients persist cursors is expensive and requires a
  version negotiation/migration decision.

## Alternatives considered

### Keep the ephemeral Leo sessions and current SSE dictionaries

This is already small, bounded, and safe from direct mutation. It lost because restart,
silent LRU/idle eviction, missing replay, and absent acknowledgements make it unsuitable for
a persistent cockpit capability. The prototype remains an implementation source, not the
target contract.

### Require WebSocket for version 1

One duplex connection could carry turns, cancellation, confirmations, effects, and frames.
It lost because HTTP commands plus authenticated fetch SSE already meet ordered server-to-
client delivery and explicit client writes. WebSocket would front-load ticketing, heartbeat,
backpressure, and replay without a demonstrated simultaneous duplex requirement.

### Free-form model-authored URLs or CLI commands

This would make tool coverage broad and easy to extend. It lost because it bypasses typed
application validation, enables shell/endpoint injection, makes risk classification
unreliable, and cannot guarantee confirmation refers to the executed command.

### Browser executes the proposed endpoint after confirmation

The current prototype points the browser at endpoint strings. This keeps the backend model
agent read-only. It lost as the durable target because proposal, confirmation, target
refresh, idempotency, audit, and result become split across two uncoordinated callers. The
coordinator executes a typed application command only after durable confirmation.

### Treat emitted UI commands as applied

This would remove acknowledgement endpoints and reduce latency. It lost because route
validation, disconnect, stale selection, and unsupported clients are observable rejection
paths. The backend must distinguish requested from applied effects.

### Reuse runtime `sessions` for operator conversations

This would reuse message persistence and existing APIs. It lost because runtime sessions
represent executions/branches, while operator conversations need proposals, effects,
replay sequences, explicit retention, and one-active-turn semantics. Overloading the noun
would create incompatible lifecycle rules in one table.

### Auto-expire conversations after the prototype's two hours

Automatic expiry bounds storage and mirrors current behavior. It lost because a persistent
operator dock promises restart/history continuity; silently deleting a conversation based
on idle time violates that promise. Explicit archive/delete keeps storage policy visible.

### Continue mutation when audit storage is unavailable

This maximizes availability. It lost because the inability to prove what was proposed,
confirmed, and executed is precisely the unsafe state for natural-language mutation.
Read-only explanation may degrade; state changes fail closed.
