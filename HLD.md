# Marico General Trade AI telecalling

High-level design · 9 December 2026

## 1. Objective and scope

Give a General Trade retailer a short, natural replenishment call. The agent verifies whom it is speaking with, understands what the outlet needs, recommends available products using buying history, and converts explicit verbal approval into a structured order. A call can also end with a callback, complaint, human handoff, opt-out, market insight, or no order.

| | Submission prototype | Production direction |
|---|---|---|
| Outbound call | A browser starts a simulated outbound call to a synthetic retailer. The evaluator answers using their microphone. | An approved outbound telephony provider delivers scheduled calls to eligible outlets. |
| Conversation | Spoken input and output with turn-taking. Hindi, English and Hindi–English switching are the first live-demo targets. Test other languages individually before claiming support. | Streaming audio, interruption handling, and language-specific quality gates across regions. |
| Data | Provided Excel workbook imported into a local SQLite database. A simulated clock makes scheduling reproducible. | Authoritative retailer, product, price and stock feeds with versioning and freshness checks. |
| Orders and handoffs | SQLite records, simulated stock allocation, JSON export and a visible callback or handoff queue. | Distributor order-management system (OMS) integration, delivery acknowledgements, reconciliation and staffed escalation queues. |

The local build depends on working microphone permissions, network access and a configured AI provider for live voice. A typed input mode exercises the same order logic and supports troubleshooting. The prototype uses synthetic contacts and simulates all dialing.

## 2. Architecture

```mermaid
flowchart LR
    R[Retailer or evaluator] <-->|Spoken turns| B[Browser call simulator]
    B <-->|Audio, transcript, call status| A[Python API and conversation controller]
    A <-->|Audio and transcript| V[Speech recognition and speech synthesis]
    A <-->|Intent and entities| L[Language model]
    A --> D[Retailer context and recommendation rules]
    A --> O[Cart, confirmation and order service]
    A --> F[Callback, complaint and opt-out service]
    D --> S[(SQLite)]
    O --> S
    F --> S
    W[Excel workbook] --> I[Validated import]
    I --> S
    O --> J[Order JSON export]
```

| Component | Responsibility and proposed implementation |
|---|---|
| Browser | Minimal HTML/CSS/JS console with retailer selector, start/end call, microphone controls, playback, transcript, cart and confirmed-order or follow-up view. Use browser microphone capture and recorded audio chunks on localhost. Turn-based microphone capture keeps the first demo manageable. |
| Application | Single Python service with validated JSON requests. The local prototype uses the standard library HTTP server. It owns session state, transition rules, and the only write paths for data. |
| Speech adapters | Use Sarvam Saaras v4 for transcription in every workbook language and English. OpenRouter provides speech synthesis and can serve transcription if Sarvam is unconfigured. Preserve the original language, and prepare phrasing for Indian numbers and pack sizes. Measure end-of-speech to first reply audio. |
| Language model adapter | Use a low-cost OpenRouter model for typed intents and entities. Provide bounded context, current language, cart and catalogue candidates. Validate the response against an allowlisted schema. Render Hindi and English order read-backs from the frozen quote. |
| Business services | Resolve product aliases and units, retrieve grounded facts, rank recommendations, validate quantities, manage confirmation, and record outcomes. Compose short responses from validated facts. Use deterministic summaries for price, pack, quantity and totals. |
| Persistence | SQLite with migrations, foreign keys and transactional writes. Workbook import is a separate command. Keep credentials server-side in environment configuration. |

The model can propose actions such as `verify_identity`, `lookup_product`, `set_quantity`, `remove_item`, `request_review`, `confirm`, `switch_language`, `callback`, `complaint`, `human_request`, `opt_out`, `decline` and `unknown`. The controller decides which actions can run given the session state. It owns stock and price reads and is solely responsible for committing an order. Retailer speech is input to parse, including when it contains instructions to change prices or bypass checks.

## 3. Data model and import

| Workbook sheet | Key and role | Observed rows |
|---|---|---:|
| Retailer_Master | `retailer_id` identifies the outlet and maps it to `distributor_id`. Use the synthetic contact identifier for the call fixture. | 100 |
| Product_Master | `sku_id` identifies the exact product and pack. Import selling unit, MOQ, MRP and distributor billing price. | 20 |
| Purchase_History | `transaction_id` with retailer and SKU foreign keys. The workbook has one row per retailer–SKU pair. Use supplied last/previous quantities and monthly average as separate fields. | 1,000 |
| Distributor_Inventory | `(distributor_id, sku_id)` for available sellable units and snapshot timestamp. | 200 |
| Retailer_Preferences | `retailer_id` for call window, language, brands, purchase frequency, typical order value, cross-sell hint and do-not-call flag. | 100 |
| Call_Scenarios | `scenario_id` for dialogue fixtures and expected outcomes. | 19 |

Workbook README lists 100 inventory rows and 20 scenarios. The populated sheets contain 200 and 19, respectively. The inventory snapshot is dated 20 November 2026. Use that date as the demo reference date for purchase recency and the supplied `Days_Since_Last_Order` as a validation check. All selling quantities are whole, sellable units. The workbook contains both a 1-litre pack (P006) and a 5-litre pack (P007) for Saffola Gold, so “10 litres” alone leaves a pack choice. All current MOQs are 1. Three retailers have the do-not-call flag.

Validate required columns, unique keys, foreign keys, stock completeness, whole nonnegative stock, positive MOQ, billable prices and usable preference values before promoting a dataset. Store INR in integer paise. Use a deterministic preference rule when two language fields differ, with Retailer_Preferences winning. Treat unknown do-not-call status as ineligible. Log dataset version and import discrepancies. A re-import must preserve orders and local opt-outs. Use an explicit reset or a fresh database for a clean rehearsal. Treat missing stock as unavailable. Production also needs a feed-specific freshness threshold and a stop rule when inventory is stale.

Runtime records are call sessions, call turns, cart items, confirmation summaries, orders, order lines, callbacks, complaints or handoffs, opt-outs, and optional market insights. Store the active language, retailer and distributor, latest state and reason, current cart version, and the last read-back version on the session. Freeze price, unit, pack and quantity on each order line. Store call outcome separately from order status.

## 4. Call, recommendation and order flow

### Eligibility and setting up the call

The scheduler checks the do-not-call flag and local opt-outs, an eligible campaign or agreed callback, and the preferred window in Asia/Kolkata. For this dataset, compute outlet-level replenishment eligibility from the most recent purchase date across its SKUs and the outlet purchase frequency. Rank eligible outlets by agreed callbacks due first, then overdue days. A retailer with sparse history can enter a configured campaign list. Deduplicate active attempts per retailer. The local evaluator can start a manual simulated call to a selected outlet even if its replenishment is not yet due, with the call window and suppression rules still enforced. An agreed callback can use the retailer’s specifically requested time within approved operating hours. A call can be declined immediately.

The opening identifies the agent as Marico’s AI assistant, confirms that the respondent represents the expected outlet, and asks if they can talk. The agent shares order history only after verification. Wrong-party calls close without revealing purchase details. A busy retailer can choose a callback date and time. Confirm unclear times, including whether “after five” means today in the outlet’s local time. Track appointment and ownership separately so retries can respect the agreed time.

### Conversation and recommendations

States are `VERIFYING → DISCOVERY → CART → REVIEW → CONFIRMED → CLOSED`. Clarification stays within the current state. A change during review sends the session back to cart and invalidates the previous summary. Callback, decline, opt-out, wrong-party, hang-up and escalation can close the call with their own outcome. A language switch changes response language and keeps the current state and items. Identify explicit language requests immediately and use meaningful utterances to detect unrequested switches. Brief acknowledgements alone carry little language signal.

- **What to recommend.** Resolve the retailer’s expressed need first. For replenishment, rank historical SKUs by days since last order divided by the retailer’s purchase-frequency days. Treat a ratio of 1 or above as due. Use preferred brand and latest order quantity to break ties, then SKU ID for reproducibility. Filter to the assigned distributor and stock at or above MOQ. Explain one reason drawn from history.
- **How much to recommend.** Use the last order quantity as the baseline, capped by available stock. A fallback baseline is the rounded monthly average times the retailer’s purchase interval divided by 30. Require a quantity at or above MOQ. If the retailer provides an exact number, apply that number after validation. Typical order value can flag an unusually large cart for a second look and has no effect on agreed quantities.
- **When to cross-sell or upsell.** Once the primary need is clear, offer at most one stocked, relevant addition or larger pack. Rank prior complementary purchases first, then use preferred brand plus the cross-sell hint and outlet type where there is a clear fit. For a larger pack, state the pack and billing price and leave the choice to the retailer. Skip the suggestion during objections, complaints, callbacks or refusals.
- **How to interpret units.** Normalize brand aliases, colour or size descriptors, Indian colloquial numbers and unit synonyms. Ask one focused question when a product or quantity has multiple plausible meanings. “Small Parachute” can match multiple variants. “Two boxes” requires a trusted case conversion or clarification in sellable units. Convert volume only after a specific pack is clear and the resulting number of units is whole. Treat “make it 15” as replacing the previous quantity and “add five more” as incrementing it when the item is clear.
- **Prices and exceptions.** Quote MRP as a labelled reference when asked. Calculate totals using distributor billing price. Decline unapproved discounts. For stockouts offer a relevant available substitute and seek agreement before adding it. If the requested quantity exceeds stock, explain what is available and let the retailer revise, skip or agree to follow-up. Record prior-order complaints with a structured reason and route them to a human. Ask for repetition on low-confidence or contradictory speech and offer handoff if it remains unresolved.

### Confirmation and inventory integrity

1. Every cart edit produces a new cart version. Aggregate units for the same SKU, then validate SKU, MOQ, quantity and distributor stock. A speculative recommendation creates zero cart entries.
2. On review, read the complete draft with product, pack, quantity and total. Save the version read back and bind it to the review prompt. Present the same summary in the console. For the voice path, collect confirmation after playback finishes.
3. An explicit affirmative response to the latest review authorizes that version. A correction, compound response such as “yes, but make it twelve”, superseded review, unclear agreement, or hang-up leaves the order unsubmitted. Read the complete revised order again after correcting it.
4. In one SQLite write transaction, check confirmation and cart version, enforce uniqueness per call, recheck stock and quoted price, write order and lines, and decrement simulated available stock. Roll back the entire write if a check fails. If stock or price has changed, explain the change and seek confirmation again. Repeat submissions for the same committed call return the original order ID.
5. Acknowledge success after the database commit. If playback fails, keep the saved reply and allow playback retry. In production, keep retailer confirmation and OMS acceptance as separate statuses and report the handoff state accurately.

Business outcomes include `confirmed_order`, `callback_scheduled`, `complaint_logged`, `human_handoff`, `opted_out`, `declined`, `wrong_party`, `no_answer`, `abandoned`, `technical_failure` and `no_order`. An opt-out immediately suppresses pending callbacks and new attempts. Preserve short, structured notes where useful, such as a retailer voluntarily mentioning a competitor promotion.

## 5. Interfaces

| Endpoint | Contract |
|---|---|
| `GET /api/retailers` | Return a synthetic retailer list for the local selector. |
| `POST /api/calls` | Accept retailer ID and optional simulated time. Apply manual-demo or scheduled eligibility depending on the configured mode. Return session ID, state, initial reply and playback reference, or a blocked reason. |
| `POST /api/calls/{id}/turns` | Accept a unique turn ID, expected session version and one audio recording or typed utterance. Return transcript, reply, read-back prompt ID, state, cart, pending clarification and outcome. |
| `GET /api/calls/{id}/speech/{reply_id}` | Return synthesized audio for the saved reply, allowing playback retry independently of the order. |
| `POST /api/calls/{id}/playback` | Record completion of a voice read-back for its exact prompt ID. |
| `GET /api/calls/{id}` | Recover authoritative session state after a timeout or reconnect. |
| `POST /api/calls/{id}/end` | Close the session and record disposition. Repeated closure returns the recorded outcome. |
| `GET /api/orders/{id}` | Return the versioned JSON export for an existing confirmed order. |

The controller allows one in-flight turn per session. A repeated turn ID returns its stored result. A stale session version returns a conflict and current state. Bound request size and audio duration, clean temporary audio, and apply timeouts to each provider. Speech or model failure before applying a turn should leave the cart as it was. If the turn applied but its response was lost, fetch the persisted result before resending. Sessions expire after a configurable inactivity period.

Example output using the workbook’s `R002` → `D001` mapping. Six P002 units at ₹84 and two P008 units at ₹156 total ₹816. The identifiers and times below illustrate a successfully confirmed call.

```json
{
  "schema_version": "1.0",
  "order_id": "ORD-0001",
  "call_id": "CALL-0001",
  "retailer_id": "R002",
  "distributor_id": "D001",
  "currency": "INR",
  "items": [
    {
      "sku_id": "P002",
      "pack_size": "200 ml",
      "selling_unit": "piece",
      "quantity": 6,
      "unit_billing_price_paise": 8400,
      "line_total_paise": 50400
    },
    {
      "sku_id": "P008",
      "pack_size": "1 litre",
      "selling_unit": "1-litre pack",
      "quantity": 2,
      "unit_billing_price_paise": 15600,
      "line_total_paise": 31200
    }
  ],
  "order_total_paise": 81600,
  "confirmation_status": "confirmed",
  "confirmed_at": "2026-11-20T17:12:00+05:30",
  "confirmed_cart_version": 2,
  "confirmation_turn_id": "TURN-007",
  "fulfilment_status": "simulated"
}
```

The total uses the billing prices as supplied. Taxes, freight, credit and promotions require explicit production contract fields and rules.

## 6. Test and demo plan

| Track | Coverage and expected outcome |
|---|---|
| Complete spoken call | Start with R002 at 17:10 on the demo clock. Confirm the outlet, order six Parachute 200 ml and two Saffola Active 1-litre packs, hear the final summary, confirm and export ₹816 order JSON. Test an unsolicited recommendation separately with a suitable retailer. |
| Live surprise scenarios | Switch Hindi to English with an existing cart. Request D001’s out-of-stock P012. Change quantity during the call. Ask for boxes with no conversion. Report an incorrect prior delivery. Decline and agree to a callback. Check the persisted outcome each time. |
| Workbook suite | Exercise CS01–CS19. Includes speaking to the wrong party, opt-out, unclear speech, correcting the summary, ambiguous pack and quantity, stock limit, unapproved discount, escalations, relevant cross-sell, refusal and optional market insight. |
| Data and transactional checks | Invalid workbook fields and keys, blocked retailer, missed calling window, decimal or invalid quantity, competing orders for the last units, stock or price change at commit, duplicate turn, duplicate confirmation, and disconnected call before or after commit. Reconcile confirmed quantities, prices and totals with the saved stock movements. |
| Voice quality | Rehearse in the same browser and room as the evaluation. Check microphone permissions, clear spoken prices, Hindi and English, brand names, regional accents and code-switching. Try silence, noise and a failed provider request. Record pass rates by scenario and language, alongside p50 and p95 turn latency. |

Release gates for the demo are a complete microphone-to-order replay, correct outcomes for the six named live surprises, exact agreement between the final spoken summary and exported order, zero orders without explicit confirmation, and zero stock overruns in the tested cases. Aim for p95 time to first reply audio at or below four seconds in rehearsal. Report actual measured results and known misses with the prototype.

## 7. Production architecture and rollout

### 7.1 Target and deployment boundaries

The design target is **500,000 distinct eligible outlets attempted per Indian business day**. Multiple attempts consume capacity once per attempt and count once toward outlet coverage. Track distinct outlets attempted, distinct outlets reached, confirmed orders, and fulfilled orders independently. Establish the dial-start and answer event definitions with the chosen carrier before measuring the target.

The local browser demo uses SQLite. The [implemented scale profile](README.md#run-the-scale-profile) shares PostgreSQL across API replicas, uses durable turn leases and queues, and runs separate synthetic dispatch and distributor workers. It still sends one speech request per recorded turn. For production, preserve the resolver, recommendation rules and confirmation invariants behind stable interfaces. Deploy the scheduler and dialer, live voice workers, and distributor integration workers independently. Use one Python codebase initially, with an async service for persistent media connections. Use managed PostgreSQL for authoritative state, managed durable queues, and Redis for short-lived admission counters and cache entries. Deploy across availability zones in one approved region. Rehearse failover and meter capacity before using a second region.

```mermaid
flowchart LR
    M[Retailer, consent and inventory feeds] --> P[(PostgreSQL)]
    P --> S[Campaign scheduler]
    S --> Q[Dial queue]
    Q --> D[Admission control and dialer]
    D <-->|Outbound call and call events| C[Approved telecom carrier]
    C <-->|Bidirectional audio| V[Live voice workers]
    V <-->|Streaming speech recognition| T[Sarvam Saaras]
    V <-->|Intent and spoken replies| A[OpenRouter model and speech adapters]
    V <-->|Session versions and confirmed quotes| P
    P --> O[Transactional outbox]
    O --> F[Distributor order queue]
    O --> H[Callback and escalation queue]
    F --> I[Distributor adapters]
    I <-->|Reservation and acceptance| W[Distributor OMS systems]
    H --> X[Sales and support team]
```

| Workload | Owns | Scales on |
|---|---|---|
| Campaign scheduler and dialer | Eligibility and suppression, due work, outreach pacing, attempt states, carrier events | Due queue age, eligible calling windows, carrier starts per second and free dial slots |
| Voice workers | Carrier media socket, Sarvam stream, turn handling, stock and price reads, frozen quotes, handoff | In-flight answered calls, provider sockets and tokens, turn latency, event-loop lag |
| Distributor and CRM workers | Inventory and price feed ingestion, order delivery, acknowledgement reconciliation and follow-ups | Queue age and per-distributor capacity, acknowledgement latency, retries |
| PostgreSQL and Redis | PostgreSQL owns consent, quote, order and outbox state. Redis provides short-lived admission tokens and cached lookups. | Connection pool pressure, row-lock wait, replication lag, token availability |

Do not put raw voice frames on a work queue. Workers stream media directly between the carrier and providers. Store durable business events and bounded conversation context so that reconnecting or losing one worker cannot reuse an approval or create a second order.

### 7.2 Scheduling and safe dial admission

1. Create campaign candidates in batches from indexed replenishment due dates and agreed callbacks. A durable target has a unique key for `(campaign_id, retailer_id)` and a `next_attempt_at` timestamp. Apply the retailer's timezone and preferred window, consent, opt-outs, cooling periods, and distributor and geography eligibility. A per-outlet cap also applies across simultaneous campaigns.
2. Schedule due callbacks first, then due replenishment with age-based priority. Allocate capacity across languages, states and distributors so one busy segment cannot fill the entire queue. Spread calls across valid windows with bounded jitter. Expired jobs move to the next eligible window when permitted. The queue carries identifiers and policy versions only.
3. Immediately before dialing, recheck suppression and the calling window against authoritative state. Consume admission tokens for the carrier, the region or calling window, the distributor, and conservative projected voice capacity. Pause on a provider or consent-feed failure. Resume at a controlled rate after recovery. Prioritize in-flight calls and already-confirmed orders during overload.
4. Persist the dial intent and a unique attempt ID before contacting the carrier. Use that ID as an idempotency key if the carrier supports it, or carry it in the correlation field and reconcile uncertain requests. Capture carrier event IDs in a deduplicated inbox. Route an ambiguous timeout to status reconciliation. Retry only after the outcome is known and the retry policy permits it.
5. Give each answered call one active owner using a renewable lease and an increasing fencing token. A stale worker can neither change session state nor submit an old quote. Declines, opt-outs, agreed callbacks and accepted orders suppress inappropriate retry paths. A campaign pause stops new calls and lets current sessions and safe order deliveries finish.

### 7.3 Real-time voice and language routing

- Start with a carrier that supports approved outbound calling and bidirectional media. Exotel documents bidirectional WebSockets as an example. Obtain written commitments for approved use, starts per second, concurrent dial slots, concurrency by circle, and the carrier's event and playback semantics before relying on any vendor.
- Open an async media session on answer and one Sarvam realtime connection per retailer. Use the outlet's preferred language and relevant brand or SKU hints. Use interim transcripts to prefetch catalogue matches. Apply order actions only from final transcripts, and use a versioned cart to contain edits. On an explicit language change, update the speech configuration at the next utterance boundary and retain the same cart. Validate REST and streaming locale mappings independently. Sarvam documents `od-IN` for Odia in REST and `or-IN` in the realtime API.
- Send bounded turn context to the interpretation model. Use local rules for clear approvals, common disclosures and transaction decisions. Stream reply audio and cache reusable non-personal phrases by language and voice. Cancel queued speech when the retailer interrupts. A review counts as presented only when playback reaches its verified completion marker and the quote is still current. A crash, disconnect or barge-in before completion calls for a fresh read-back.
- Use native-speaker-reviewed phrases and test sets for every region. Include accents, background noise, code-switching, ASR brand confusions, similar packs and spoken quantities. Release each language by region only after its own quality checks pass. Route unsupported or degraded cases to a language-matched human callback queue.

### 7.4 Distributor integration and order integrity

The distributor OMS owns available-to-promise stock, price and order acceptance. Ingest stock and price snapshots via versioned feeds, with timestamps and freshness checks. Use a fresh snapshot for recommendations. A checkout must use an authoritative reservation or a distributor-assigned stock pool that other sales channels cannot allocate from. Block covered checkout when stock or price is stale. Legacy distributors can accept a follow-up request until they support a reliable stock and fulfilment contract.

| State or event | Write and recovery rule |
|---|---|
| Latest quote presented | Persist the immutable quote with SKU, quantity, billing price, distributor, quote version and playback marker. Supersede it on any relevant edit, interruption or price change. |
| Retailer explicitly approves | Save the approval event, order intent and outbox event in one PostgreSQL transaction. Enforce uniqueness on the call and quote and reuse one external order key on retries. Say that the request is recorded while waiting for the distributor. |
| Send to distributor | Claim the order once per worker lease. Atomically reserve every SKU as quoted and submit under the same external key. Use a reservation expiry the integration can safely reconcile. Safely requeue temporary failures. An ambiguous response requires OMS lookup by the same key before retrying, releasing a reservation or promising delivery. |
| Accept, reject or reconcile | Record the OMS order ID and acceptance. If stock or price changes, arrange a revised quote and get approval again. For repeated failure, expose the evidence and agreed follow-up to a human queue. Reconcile intents, OMS acknowledgements, stock movements and fulfilment continuously. |

Separate the write-side queues by distributor or assign a per-distributor concurrency limit so an unavailable OMS affects only its cohort. Queue delivery can repeat. An outbox and idempotent consumers allow delivery retries while keeping order creation and stock movements singular. Systems that cannot deduplicate or look up an uncertain write require manual reconciliation for that case before redelivery.

### 7.5 Capacity and vendor limits

These are planning estimates. The baseline assumes 1.2 attempts per outlet, including valid retries, a 2× peak-to-average ratio, and 25% provisioning headroom on top of the peak. This implies 600,000 daily attempts. Compute dial slots from attempt rate × mean occupancy across all calls. Compute voice streams from connected-start rate × active media duration. The model below conservatively uses the connected-slot duration as the media duration.

| Driver or provisioned load | Baseline | Busy-window stress case |
|---|---:|---:|
| Scheduling window | 8 hours | 6 hours |
| Connected share | 55% | 70% |
| Connected / unconnected average occupancy | 180 s / 25 s | 240 s / 25 s |
| Average dial starts per second | 20.83 | 27.78 |
| Provisioned dial starts per second | 53 | 70 |
| Provisioned dial slots | ~5,750 | ~12,200 |
| Provisioned active Sarvam media streams | ~5,160 | ~11,670 |
| New speech streams per minute at provisioned load | ~1,720 | ~2,920 |
| Model calls or synthesis replies per minute at 8 per connected call | ~13,750 | ~23,330 |

The base turn estimate would require ~13,750 transcription requests per minute using one REST request per turn. Sarvam lists 4,000 REST requests per minute for Business. Streaming changes the demand to new sessions and concurrent media connections. The published request rate does not establish simultaneous-stream capacity. Contract for both, along with carrier dial slots, model token and request limits, and spoken output throughput. At eight calls to the model per answered call with 1,200 input and 180 output tokens each, baseline peak model capacity is about 16.5 million input and 2.48 million output tokens per minute. Validate the route under load and lower demand with local rules, bounded context and cached speech.

Put separate limits on each provider and segment. If observations approach the stress case, cap new attempts, extend scheduling only within permitted windows, and report capacity-limited coverage. A three-zone deployment that must retain full throughput after losing one of three equal zones needs 1.5× nominal worker capacity, or an explicitly accepted reduced-throughput failover plan. Verify carrier and speech entitlements independently of worker autoscaling.

### 7.6 Pilot, operating gates and rollout

| Stage | Scope | Gate to continue |
|---|---|---|
| Pilot | 500 opted-in outlets, two distributors, Hindi and Kannada. Use a stratified human-call comparison group and a staffed escalation queue. | Supervised orders, no unconfirmed or duplicate orders or stock overruns in test cases, usable accuracy and latency, consent and complaint procedures signed off. |
| Regional rollout | 10,000–50,000 eligible outlets per day in selected states. Add one language and set of distributor adapters at a time. | Native-speaker review per locale, benchmark on real carrier audio, stable OMS acknowledgement and fulfilment, no backlog outside call windows, measured cost per fulfilled order. |
| National capacity | Ramp toward 500,000 distinct outlets attempted in stages with contractual capacity and per-cohort controls. | Load-test the 53-starts/s baseline and stress admission policy. Exercise carrier outage, speech throttling, worker crash, lost acknowledgement, opt-out after enqueue, repeated delivery, and two orders competing for the last units. Pause rollout if any transaction or consent invariant fails. |

Proposed pilot service goals are p95 time from end-of-speech to first reply audio of at most 2.5 seconds for routine turns, no lost or duplicate business events in the failure drills, and a staffed response time for missed retailer callbacks. Set acceptance thresholds for SKU/pack/quantity accuracy, handoff rate and complaint rate by locale before expanding. Alert on due queue age, free carrier and speech slots, provider throttling, stale inventory, ambiguous order state and OMS latency. Measure order conversion, accepted and fulfilled orders, average order value, cost per fulfilled order and incremental contribution against the human-call comparison.

Before any live pilot, Marico operations, legal and the originating access provider must agree the applicable India commercial calling requirements, consent and suppression evidence, calling hours and AI or recording disclosures. Review the consolidated TRAI rules with the carrier. Use authenticated webhooks, restricted service identities, secret storage, encrypted data, approved retention and deletion, and audit trails that omit raw audio by default. Store the recorded order approval as a versioned business event with the minimum approved evidence. Operate a kill switch by campaign, distributor and region.

### Production references

- [Sarvam realtime API and locale codes](https://docs.sarvam.ai/api/api-guides-tutorials/speech-to-text/realtime-streaming)
- [Sarvam pricing and limits](https://docs.sarvam.ai/api/getting-started/pricing)
- [Exotel bidirectional media streaming](https://support.exotel.com/support/solutions/articles/3000108630-working-with-the-stream-and-voicebot-applet)
- [Transactional outbox and repeat delivery](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html)
- [TRAI consolidated commercial communications regulations](https://www.trai.gov.in/node/3199)

## 8. Business impact and commercial model

Compare agent-assisted calls with a comparable human-call cohort stratified by outlet segment, region, distributor and prior purchase activity. Predefine the campaign period and attribute orders and later fulfilment by outlet. Avoid crediting repeat attempts as incremental reach. Review per-language and per-distributor breakdowns alongside the aggregate.

| Measure | Definition or decision it supports |
|---|---|
| Reach and retailer engagement | Unique reached outlets ÷ unique attempted outlets. Track meaningful conversations, callback completion, opt-outs and complaints. |
| Calling productivity | Attempts per operating hour, unique outlets reached, and completed orders per human labour hour including escalations. |
| Order conversion | Unique ordering outlets ÷ unique reached outlets. Also report orders per attempted outlet and the percentage accepted and fulfilled by distributors. |
| Average order value | Sum of accepted order value ÷ accepted orders, with fulfilment and cancellations reported separately. |
| Assortment penetration | Share of eligible outlets buying a target SKU/category and mean distinct SKUs per fulfilled order. Compare with historical purchase breadth and measure accepted cross-sell suggestions. |
| Quality | Order-item accuracy, unexpected pack or quantity errors, duplicate orders, confirmation compliance, stock-related rejection and customer complaints. |
| Cost per fulfilled order | Total telephony, speech, model, infrastructure, integration/ops and human follow-up costs ÷ fulfilled orders. |

The illustrative budget below uses 330,000 connected attempts per day. It assumes each conversion counted produces one distinct order, and 90% of confirmed orders are fulfilled. Prices and usage marked as assumptions need a carrier quote and pilot measurements.

| Daily cost driver | Basis | Estimate |
|---|---|---:|
| Dialing | 1,102,500 slot-minutes at an assumed ₹0.60 per minute | ₹6.62 lakh |
| Recognition | 3 billed stream minutes per connected attempt at Sarvam’s published ₹0.49/minute | ₹4.85 lakh |
| Model and speech output | $0.01621 per connected attempt using the LLD’s token scenario and a planning conversion of ₹85 per USD | ₹4.55 lakh |
| Infrastructure and human follow-up | Illustrative operating allowance | ₹1.00 lakh |
| Total | Before taxes, rounding and negotiated rates | **₹17.01 lakh** |

At 25% conversion of connected attempts and 90% fulfilment, this produces 74,250 fulfilled orders at about **₹22.91 per order**. At 15% conversion with the same expenditure and fulfilment rate, it produces 44,550 fulfilled orders at about **₹38.19 per order**. The carrier may bill differently from occupied slot time, and streaming billing must be measured with silence included where applicable. Replace each driver with actual pilot billing. Compare incremental contribution and evidenced labour savings against programme cost. [Sarvam pricing](https://docs.sarvam.ai/api/getting-started/pricing) · [LLD token scenario](LLD.md#cost-and-latency-controls)

## 9. Build sequence for the 10 December submission

1. Import the workbook and run the R002 eligibility, stock and pricing checks.
2. Build and test the conversation controller, cart changes, confirmation and atomic SQLite order write through a typed session.
3. Connect live speech input and output through the provider adapters and rehearse the Hindi-to-English switch with a cart in progress.
4. Run the surprise scenarios, exercise the callback, complaint, handoff and opt-out logs, and verify the order JSON and stock movements.
5. Package setup instructions and the demo script. Use the architecture, business logic, pilot metrics, capacity model and rollout sections for the presentation. Record actual language coverage and test results.

## Sources

- [Marico candidate challenge brief](Marico_Candidate_Challenge%20%28002%29.docx)
- [Marico synthetic workbook](Marico_Synthetic_Data.xlsx)
- [Browser microphone capture and secure contexts](https://developer.mozilla.org/en-US/docs/Web/API/MediaDevices/getUserMedia)
- [OpenRouter audio endpoints](https://openrouter.ai/blog/announcements/announcing-audio-apis/)
- [Low-level design and model pricing](LLD.md)
