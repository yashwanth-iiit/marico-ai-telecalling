# Marico General Trade AI telecalling

Low-level design · 9 December 2026 · [High-level design](HLD.md)

## 1. Runtime and delivery

Run one Python application on loopback, serving a vanilla HTML/CSS/JavaScript console and JSON API on the same origin. The prototype uses SQLite, an `openpyxl` workbook importer, validated JSON contracts, and standard library HTTP. See the [setup and verification instructions](README.md). Create a separate database per rehearsal to restore the stock baseline explicitly. The app has no telephony side effects. The simulated call starts when a selected outlet passes eligibility and the browser plays the agent’s greeting.

| Module | Implementation contract |
|---|---|
| `db.py`, `schema.sql` | Open a connection per request or worker operation. Enable foreign keys, WAL and a busy timeout. Apply numbered schema migrations. Provide a short write-transaction boundary and an authoritative clock. |
| `import_workbook.py` | Read the six populated sheets, type and validate rows, then write an immutable baseline with an SHA-256 workbook fingerprint. A repeated import of the same workbook is idempotent. |
| `catalog.py` | Normalize SKU aliases, retrieve plausible SKU candidates, check pack conversions and current stock, and return grounded billing/MRP facts. |
| `eligibility.py`, `recommend.py` | Apply suppression and calling windows, rank campaign candidates and recommend products and quantities reproducibly from the approved dataset. |
| `intents.py`, `openrouter.py` | Define and validate turn interpretation. Use local parsing for a narrow set of exact phrases. Supply bounded model context for other utterances. Implement transcription, interpretation and speech through independent adapters. |
| `calls.py` | Own state transitions, pending clarification, prompts, turn replay, timeouts and follow-up disposition. Persist one result per applied turn. |
| `orders.py` | Build and freeze a quote. Commit confirmed orders and stock movements atomically. Export immutable order JSON. |
| `presentation.py` | Use regional-language templates or a validated localization adapter to turn saved facts into speech. The browser shows the same authoritative lines and total. |
| `api.py`, `static/` | Wire application routes. Show call, transcript, cart, saved orders and follow-up outcomes. Capture and play audio, handle recovery, and acknowledge finished playback. |

The prototype groups schema, import and eligibility in `data.py`. `server.py` serves the API and browser files, and `agent.py` owns call and order writes. The deployment profile in the README adds shared PostgreSQL storage behind multiple API replicas. Both database modes store the call and frozen order as JSON records and use database-backed turn leases, version checks and transactional writes. `jobs.py` provides fenced queue claims and `worker.py` runs synthetic dispatch and acknowledgement consumers. The logical storage design below also covers further production changes, such as separate quote and line tables.

### Runtime settings

| Setting | Initial value or behavior |
|---|---|
| `OPENROUTER_API_KEY` | Read from the server environment or a git-ignored local environment file. Omit from logs, HTML and submission archives. |
| `SARVAM_API_KEY` | With this key, `saaras:v4` handles speech recognition for all workbook languages and English. Uses `codemix` and passes the current locale and catalogue terms. |
| `OPENROUTER_MODEL` | `google/gemini-3.1-flash-lite` for typed interpretation. |
| `OPENROUTER_STT_MODEL` | `openai/whisper-large-v3-turbo` for multilingual transcription. |
| `OPENROUTER_TTS_MODEL`, `OPENROUTER_TTS_VOICE` | `google/gemini-3.8-flash-lite-tts`, `Kore`. Validate the configured voice and format in a paid smoke test. |
| `DATABASE_PATH` | Local writable SQLite file. |
| `DEMO_CLOCK` | Default reference date 20 November 2026. Select a simulated local time inside the chosen retailer’s window. Use real UTC for latency, leases and expiry. |
| `APP_MODE` | `demo` for simulated calls. Use a separate test adapter that feeds named fixtures with no provider charges. Show the active input and provider mode in the UI. |

Keep keys server-side and model IDs configurable. Speech recognition uses Sarvam when its key is configured. Interpretation and speech synthesis use OpenRouter. Run a readiness check with short voice fixtures before the demo. Verify the actual speech media type and decode it in the browser, wrapping raw PCM in a WAV container if returned by the configured model. Select an Indian English or regional voice when the configured provider offers a tested one. The review prompt is spoken, and a text fallback remains available for troubleshooting.

### Cost and latency controls

- Call the model once per substantive turn. Handle narrow, exact responses locally when the state permits, such as a standalone clear affirmative in review, an exact opt-out phrase, or a direct language-switch command. Preserve AI interpretation for free-form speech and compound requests.
- Send only the current phase, language, current utterance, recent turns, pending prompt, current cart and relevant catalogue facts. Cap the transcript at four recent exchanges, cap output at 320 tokens for ordinary extraction, and use the lowest tested reasoning setting. Retrieve only the relevant product candidates. Never send the workbook, contact IDs or a full history to the model.
- Use provider timeouts, a bounded turn deadline and explicit retries after transient failures. Log separate timings and usage for STT, interpretation and TTS. For timeouts of uncertain billing status, avoid blind retries. A limited in-memory audio cache keyed by model, voice, language and exact reply text permits replay without a new paid request. Expire entries and bound total size.
- Log per-call usage, including attempts, input/output tokens, audio seconds or provider billing units, and reported cost where available. Set a configurable billable turn limit per call. A test run uses injected responses by default. Budget a separate, small live smoke run after wiring credentials.

| Component | Example assumptions | Planning cost per call |
|---|---|---:|
| Transcription | 60 seconds at $0.000011 per billed second, using the published Groq-hosted rate for planning | $0.00066 |
| Intent model | 8 requests averaging 1,200 input and 180 output tokens, at $0.25/$1.50 per million | $0.00456 |
| Speech synthesis | 800 input text tokens and 1,875 billed output audio tokens, at $0.50/$6 per million | $0.01165 |
| Total | Model and speech estimates under these usage assumptions | **$0.01687** |

The OpenRouter-only example budgets **about 1.7 US cents per simulated call**. With Sarvam speech recognition, replace the example transcription charge with **₹0.49 per minute of audio** at the published pay-as-you-go rate. Actual cost depends on audio tokens, provider minima, routing, retries, localization calls and account charges. The estimate covers neither phone minutes nor production operations.

## 2. Storage and invariants

Use UUIDs for runtime entities, integer paise for money, positive integer selling units for cart/order lines, and ISO-8601 datetimes. Store effective simulated business time and real record time independently. Make state and outcome enums explicit. Use bound SQL parameters for every query.

| Table | Key fields, constraints and indexes |
|---|---|
| `dataset_imports` | `fingerprint PK, imported_at, inventory_as_of, row_counts_json`. Store one active baseline in the prototype database. A different fingerprint requires a separate database. |
| `retailers`, `preferences` | `retailer_id PK` and one matching preference row. Unique synthetic contact. Store distributor, outlet metadata, language, window, purchase frequency, preferred brands and suppression flag. |
| `products`, `stock`, `history` | `sku_id PK`. Stock PK `(distributor_id, sku_id)` with separate baseline and remaining units. History PK `transaction_id`, unique source retailer/SKU pair, index `(retailer_id, order_date)`. Store billing/MRP paise, pack, optional net content in ml or grams, selling unit and MOQ. |
| `calls` | `call_id PK, start_request_id UNIQUE, retailer_id, distributor_id, state, language, mode, business_time, version, cart_version, latest_review_id, outcome, pending_json, active_turn_id, lease_until, updated_at`. Partial unique index for one active call per retailer. |
| `turns` | PK `(call_id, turn_id)`. Store base version, request hash, accepted transcript, parsed action summary, exact reply and saved response. Same ID and request replay that response. Changed payload with same ID returns a conflict. |
| `cart_items` | PK `(call_id, sku_id)`. Quantity and quoted price. Cart version advances only when order facts change. State version also advances for non-cart transitions. |
| `reviews` | `review_id PK, call_id, cart_version, quote_json, total_paise, reply_id, presented_at, presented_by`. Quote captures sorted order lines, billing prices, business date and distributor. Latest review pointer becomes invalid after a cart edit or material review interruption. |
| `orders`, `order_lines` | `order_id PK, call_id UNIQUE, review_id UNIQUE, confirmed_turn_id, amount_paise, currency, confirmed_at, fulfilment_status`. Line PK `(order_id, sku_id)`, frozen product name, pack, selling unit, quantity, price and total. Foreign key to confirming turn may be deferred until transaction commit. |
| `stock_movements` | PK `(order_id, sku_id)`; signed allocation delta and distributor ID. Sum of movements plus baseline equals remaining units. Guard against negative remaining stock. |
| `followups` | `followup_id PK, source_call_id, retailer_id, kind, scheduled_at, preferred_language, short_reason, status`. Index `(status, scheduled_at)`. Kinds include callback, complaint and human handoff. Allow an owner queue and a due callback to be claimed by one simulated attempt. |
| `opt_outs`, `call_scenarios`, `call_events` | Opt-out PK retailer, with source call and time. Test scenario PK scenario ID. Events record decisions and timings, using short structured metadata. |

Foreign-key checks and workbook validation run before replacing any staged data. Diff required field names and report the source row. Preserve source IDs, amounts and dates. Review the count mismatch with the workbook README as an import notice. Missing stock fails closed. Raw audio stays in memory or a bounded temporary file and is discarded after transcription. Limit transcripts to local demo data and omit credentials and raw audio from telemetry.

## 3. HTTP and browser contracts

| Route | Required fields and behavior |
|---|---|
| `GET /api/health` | Report DB and provider configuration readiness. A separate paid smoke command verifies actual provider responses. |
| `GET /api/retailers` | Synthetic outlet ID/name, city, language and effective call window. Exclude purchase history. Provide a visible eligibility reason for a blocked outlet. |
| `GET /api/candidates?at=...` | Rank eligible outlets and due callbacks using the simulated time. Show campaign or callback reason. |
| `POST /api/calls` | `request_id, retailer_id, effective_at, mode`. Validate time zone, eligibility, suppression and overlap. Return initial reply, reply ID and version. |
| `POST /api/calls/{id}/turns` | JSON fields `turn_id, expected_version, active_review_id?` plus either `utterance` or a base64 `audio` value and its `format`. Accept configured browser audio codecs or WAV, enforce an upload size limit and cap voiced turns at 20 seconds in the console. Return authoritative state, transcript, reply, reply ID, review ID if applicable, cart, outcome, order/follow-up ID and new version. |
| `GET /api/calls/{id}` | Current state, cart, latest reply and recent turns to recover after browser refresh or request loss. |
| `GET /api/calls/{id}/speech/{reply_id}` | Speak only saved replies for that call. Return configured audio bytes. Replays use the same saved text and cached audio when available. |
| `POST /api/calls/{id}/playback` | `reply_id, review_id`. Idempotently acknowledge that the matching latest quote audio finished. Reject stale or mismatched IDs. |
| `POST /api/calls/{id}/end` | Explicit hang-up or simulated no-answer event. Preserve an existing confirmed order. Cancel any uncommitted review and close the call. |
| `GET /api/orders/{id}`, `GET /api/followups` | Retrieve a versioned order export in the HLD format or inspect saved callback and escalation records. |

Errors carry `code, message, retryable, current_version?`. Return HTTP 409 for stale versions, duplicate identifiers with different payloads, and an active turn conflict. Use 422 for invalid inputs, 404 for unknown IDs, and a retryable provider error for unavailable transcription. A dropped response triggers a read of call state or replay using the original request ID.

The browser follows `idle → agent speaking → listening → processing`. Start or stop the recording per turn. Never start a recording during playback. Resume listening only on successful playback completion or the evaluator explicitly choosing typed mode. Text review confirmation is bound to the visible quote’s review ID. A voice review must have recorded playback completion and a later affirmative turn bearing the same review ID. Playback errors show a retry action. A transport or speech error does not advance cart state.

## 4. Interpretation and conversation controller

```text
Speech recording → transcript → turn interpretation → validated business action
                    typed input ↗                          ↓
                                              saved reply and call state
                                                        ↓
                                                 speech synthesis
```

### OpenRouter adapter contract

1. When Sarvam is configured, send audio to `POST /speech-to-text` as multipart with `saaras:v4`, `codemix`, and the active locale. Map the app's Odia code `or` to Sarvam's `od-IN`. Without a Sarvam key, use OpenRouter `POST /api/v1/audio/transcriptions`. Preserve the transcript's original language.
2. Send normalized text to `POST /api/v1/chat/completions`. Use strict JSON Schema with `provider.require_parameters: true`. Constrain every object to known fields. Parse into server-side types even if the provider validates its own response.
3. Send saved reply text to `POST /api/v1/audio/speech` using the configured voice. Use the response’s actual content type and validate the audio. Keep audio generation outside the order transaction so sound failure cannot cause duplicate allocation.

The intent payload has `language` (BCP-47 or null), `identity` (verified, denied or unknown), `availability` (available, busy or unknown), `actions` (at most four), and `needs_clarification`. Each action includes `kind`, a literal `product_phrase` or candidate SKU, `quantity` as a numeric value or null, `unit`, `quantity_mode` (set or add), and `detail` for a callback or issue. Nullable fields are explicit. Supported actions are product or price question, stock need, recommend, add/update, remove, review, confirm, language switch, callback, complaint, human request, opt-out, discount, decline, market insight and unclear. Record the retailer’s exact expression for ambiguous quantities.

Use model interpretation for colloquial forms such as `dedh` (1.5) and ambiguous code-switching. The controller converts an explicit volume only after the pack is resolved and divisibility is exact. A fractional number of selling units triggers clarification. Validate the model’s proposed SKU against locally resolved candidates, and reject model-supplied confirmation with corrections, conditions, missing context or an ambiguous transcript. A positive classification by the model alone never authorizes a commit. Prefer strict, localized affirmative phrases. If the response falls outside the allowlist, ask for a short explicit confirmation in the current language. Keep spoken prices and quantities grounded in the persisted quote. Hindi and English use deterministic critical templates. Other workbook languages use locale-specific templates or a validated localization pass with protected placeholders. Exercise each locale before including it in demonstrated coverage.

### State transitions

| Current state | Input and condition | Result |
|---|---|---|
| `VERIFYING` | Correct outlet and available | `DISCOVERY`. Open with a question about stock or a grounded suggestion. |
| `VERIFYING` | Correct outlet, availability unclear | Ask whether they have a minute. Reconfirm the outlet only if identity itself is unclear. |
| `VERIFYING` | Wrong party | `CLOSED/wrong_party`. Reply without order or account detail. |
| `DISCOVERY` or `CART` | Grounded product and quantity | Validate complete edit, apply it, advance cart version and acknowledge. Use one clarification if line identification or unit is ambiguous. |
| `CART` | Ready to order | Build frozen quote from current stock and billing prices. Move to `REVIEW` and speak every item and total. |
| `REVIEW` | Correction, including “yes, but …” | Invalidate old review, apply valid edits and read back the revised quote. If edit needs clarification, ask before a fresh review. |
| `REVIEW` | Language switch or a question interrupting review | Continue in the requested language, answer the question if any, then issue a fresh read-back for confirmation. |
| `REVIEW` | Standalone explicit approval bound to the current presented review | Atomically commit an order, record `confirmed_order` and return the reference. |
| Any active state | Opt-out, human request, complaint, callback, clear decline or hang-up | Apply the relevant disposition. Record follow-up only when justified. An opt-out suppresses pending callbacks and new calls. A callback requires a concrete agreed time. |
| Any active state | Unclear input or silence | Repeat a short question. After two unresolved attempts on the same issue, offer a human follow-up or close according to the retailer’s response. |

Handle opt-out and wrong party first, then human request or complaint, callback/decline, edits, and confirmation. A proposed language switch updates language before rendering the reply. If speech is meaningful and clearly changes language, update reply language while preserving context. Keep a typed language selector available for evaluator setup, while demonstrating at least one conversation-driven switch via speech.

### SKU, quantity and recommendation details

- Normalize case, whitespace, scripts and pack numbers. Extract brand, product family, variant and size. Resolve an explicit SKU or unique match from an alias index. Ask with up to three concrete options when ties remain. An out-of-stock exact match is still the requested SKU and triggers a stockout response. Offer another option only after explaining availability.
- Keep a pending object tagged with purpose, candidate SKUs, pending quantity and turn expiry. A response such as “the 200 ml one” or “six pieces” can resolve it. A new unrelated request replaces the pending object.
- Support pieces, packs, bottles, sachets and explicit volumes where the catalogue defines the pack. Boxes and cases require known units per case. “Saffola Gold, ten litres” shows 1-litre vs 5-litre. “Ten litres in five-litre packs” resolves to two P007. “Make it 15” uses the active line only when unambiguous. “A few more” requires a number.
- Validate all requested edits in a turn together. Return specific clarification without mutating the proposed batch when one line remains ambiguous or invalid. For quantity greater than stock, offer available quantity but require the retailer to choose it. A cart line never starts with a guessed or clamped request.
- Rank due products using HLD recency and purchase frequency, then preferred brand, last quantity and SKU ID. Cap only a **suggested** quantity by available stock. On confirmed primary intent, recommend at most one relevant stocking or pack-size opportunity. Distinguish an existing Saffola purchase from an assortment-expansion suggestion. Explain the reason and stop after a refusal.
- For callback parsing, use the outlet’s local time. “After five” carries a time boundary and may need both a date and exact slot. Read back the resolved appointment and require agreement. On complaint, store a concise issue and the responsible distributor or sales queue. Market insights are optional and carry a no-order outcome.

## 5. Turn and order transaction

1. In a short write transaction claim the turn if call version matches and no live lease exists. On repeat, return the saved result or report processing. Use an expiring random lease token and real UTC time to recover an abandoned worker.
2. Perform speech and model requests outside the database write transaction. Inspect current products and history to build context. This stage writes no cart, order or stock change.
3. Start a short `BEGIN IMMEDIATE` transaction. Verify lease ownership, call version, and that the call is active. Load authoritative cart and inventory for business operations. Persist the turn and response alongside its side effects. On failure rollback and release the lease if still owned. A stale worker cannot publish after the lease has changed.
4. To commit, check that the role is verified, the call is in review, the presented review ID equals the latest active review, cart version and lines match the frozen quote, and the new utterance explicitly approves it. Ensure every SKU remains priced as read and in stock. Return the previously committed result for a successful idempotent replay.
5. Insert the order and lines and apply guarded per-line updates of the form `UPDATE stock SET remaining_units = remaining_units - ? WHERE distributor_id = ? AND sku_id = ? AND remaining_units >= ?`. Check one row updated for every line, save movement rows, and set call outcome plus saved response in the same transaction. Guard with unique order per call and review ID. Roll back the entire write if any line fails.
6. If price or stock changed, save a clarification response in a fresh transaction if required, invalidate the quote, and return to cart/review with the relevant facts. Never silently amend an agreed price or quantity. Confirm service-level completion before generating success audio.
7. Ending a call invalidates its active lease and review unless the commit already completed. A callback claim or opt-out uses the same transactional boundary. Opt-out also cancels queued callbacks.

**Required invariant.** A committed order has one verified retailer, one distributor, one quote presented to the retailer, one explicit confirming turn, and stock allocation for every frozen line. A technical retry must preserve that one-to-one relationship.

## 6. Acceptance and handoff

Build and verify in this order. Each checkpoint adds to the previous one.

| Checkpoint | Evidence required |
|---|---|
| Data and domain | Import all six sheets and verify 100 retailers, 20 SKUs, 1,000 history, 200 stock, 100 preferences and 19 scenarios. Check blocked retailers, calling windows, exact billing prices and pack conversion. |
| State, quote and order | Run the R002 scenario with six P002 at ₹84 and two P008 at ₹156, getting ₹816 and one stock movement per line. Exercise correction after read-back, stale quotes, a mismatched playback ID, retries, and competing allocations. |
| Working voice | In the browser, start the simulated outbound call, speak naturally, hear the reply and final quote, and explicitly confirm by voice. Validate Hindi, English and switching mid-call. Replay a reply after speech failure. Report each additional tested language separately. |
| Surprise and exception suite | Drive all 19 workbook scenarios through the controller. Include six live-demo surprise cases, no-confirmation/hang-up, suppression, provider timeouts, and complaint and callback persistence. Verify relevant data records for each call. |
| Submission package | Runnable prototype, setup and demo notes, HLD and LLD, evaluation evidence and the presentation covering product/technology architecture, business logic, impact and production scale. Use the HLD’s capacity and cost assumptions and label pilot metrics as proposed until measured. |

Do a transcript-level suite with deterministic fixtures, then a small authenticated run to verify actual transcription and synthesis formats, instruction adherence, language accuracy and costs. Capture end-of-speech to first audio, exact line accuracy and confirmed-order count. A typed replay demonstrates dialogue and order logic. Demonstrated spoken coverage requires microphone-to-audio testing on the configured provider.

## Provider references

- [OpenRouter transcription and speech endpoints](https://openrouter.ai/blog/announcements/announcing-audio-apis/)
- [Structured output and provider routing](https://openrouter.ai/blog/tutorials/structured-output-llm/)
- [Whisper Large V3 Turbo on Groq](https://openrouter.ai/provider/groq)
- [Gemini 3.1 Flash Lite model and rates](https://openrouter.ai/google/gemini-3.1-flash-lite/api)
- [Gemini 3.8 Flash Lite TTS model and rates](https://openrouter.ai/google/gemini-3.8-flash-lite-tts/)
- [Gemini TTS language and voice details](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/text-to-speech/overview)
