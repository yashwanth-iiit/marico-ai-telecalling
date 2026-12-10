# Marico retail call simulator

Run a simulated outbound voice call to a fictional General Trade outlet. The agent checks the workbook’s purchase history and distributor inventory, reads the draft aloud, and exports a confirmed order for the simulated distributor. The project opens only a local web server. Actual dialing and distributor fulfilment are modeled in the [high-level design](HLD.md). The [low-level design](LLD.md) describes the application and test plan.

## Start locally

Python 3.11 or newer is required. From the project folder, run

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m marico.server
```

Open [the browser simulator](http://127.0.0.1:8765/). Python imports the supplied workbook on first launch. The app uses the workbook’s 20 November 2026 stock snapshot as the simulated clock date and selects the start of each outlet’s calling window. Orders allocate stock in `.runtime/demo.sqlite3`. Use `--database .runtime/rehearsal.sqlite3` with a new filename to rehearse from the original stock levels. Use `--port 8766` if the default port is occupied.

## Run the scale profile

The scale profile runs the same browser flow with a shared PostgreSQL database. Nginx distributes HTTP requests across the API replicas. A turn can start on one replica and continue on another. A database lease prevents overlapping paid requests for the same call, and the checkout transaction locks stock rows in SKU order and writes the order and its delivery job together. Jobs can be claimed by multiple workers with expiry and fenced completion.

```bash
docker compose up --build --scale api=2 --scale orders=2 -d
```

Open [the scale profile](http://127.0.0.1:8766/). Port 8765 can continue serving the SQLite demo. The Compose stack reads the API keys from `.env`, stores its own workbook import and order history in PostgreSQL, and publishes only the loopback proxy port. Its database credential is for the local simulation. For an existing PostgreSQL deployment, install `requirements-scale.txt` and pass a PostgreSQL URL through the environment variable `MARICO_DATABASE_URL` to each process. The shell environment, rather than the app’s local OpenRouter/Sarvam key file loader, supplies that variable. For a shared deployment, add authentication, TLS ingress, and managed secrets.

```bash
docker compose exec dial python -m marico.worker enqueue --at 2026-12-09T17:10:00+05:30
docker compose exec dial python -m marico.worker status
```

The scheduler pages through eligible outlets, prioritizes agreed callbacks, and enqueues at most one synthetic dispatch per outlet and simulated day. The dial worker rechecks eligibility and starts a session in the simulator. A confirmed browser order queues a delivery for the order worker. Reload its JSON after delivery to see `simulated_distributor_acknowledgement`. A dedicated job consumer may filter by `--distributor D001`. Carrier dialing, real-time media streaming, and real OMS delivery are production integrations described in the HLD. This profile exercises local record-based dispatch, ordinary request/response audio, and a synthetic OMS acknowledgement.

On a disposable PostgreSQL instance, the scheduler enqueued 500,000 generated outlets in 147.4 seconds. This measures queue creation on one local machine. A separate check alternated turns across two HTTP processes and confirmed one ₹816 order. Two independently launched order workers produced one distributor acknowledgement. In the Compose check, the same call completed through Nginx after one API container stopped mid-call.

Run replication and queue tests against a PostgreSQL database where your role may create schemas. Each case creates and removes only its own test schema.

```bash
.venv/bin/python -m pip install -r requirements-scale.txt
MARICO_TEST_POSTGRES_URL=postgresql://... .venv/bin/python -m unittest discover -s tests -v
```

## Enable live voice

Copy `.env.example` to `.env`, then set `OPENROUTER_API_KEY` in that local file. The value stays on the server and the file is git-ignored. Restart the server, reload the tab, and choose **Voice**. The browser requests microphone access at the start of the first recording. Use **Stop and send** at the end of each utterance. Recording also stops after 20 seconds. The final order can be confirmed only by a spoken approval after the read-back has finished (in Voice mode).

Optional: verify the three paid endpoints with short generated Hindi and English samples before rehearsing in the browser.

```bash
.venv/bin/python -m marico.smoke_voice --language both
.venv/bin/python -m marico.smoke_voice --order
.venv/bin/python -m marico.smoke_voice --language kn --order
.venv/bin/python -m marico.smoke_voice --language all
```

Set the separate `SARVAM_API_KEY` in the local `.env` to use **Saaras v4** for speech recognition in all workbook languages and English. The simulator passes the active locale, keeps English and regional-language speech in the same transcript, and biases recognition toward catalogue terms. OpenRouter supplies Gemini 3.1 Flash Lite for interpreting turns and Gemini 3.8 Flash Lite TTS for replies. Leaving the Sarvam key blank uses OpenRouter transcription, with Whisper Large V3 Turbo for general use and Chirp 3 for Kannada. Input, model tokens, audio, and retries determine actual spend. The LLD’s worked estimates use published rates. Set a spending limit on the OpenRouter key to control account-wide costs.

## Demo run

1. Select **R002 · Modern Kirana Store** at **17:10 IST** and start a call.
2. Respond “Yes” to the retailer and availability prompts. To switch, say “Switch to English.”
3. Say “Send six pieces of Parachute Coconut Oil, 200 millilitres, and two packs of Saffola Active, one litre.”
4. Say “Read back the order.” Expect six units at ₹84, two at ₹156, and a total of ₹816.
5. Say “Yes, confirm” after the read-back. Download the order JSON and verify retailer R002, distributor D001, P002 × 6, and P008 × 2.
6. Expand **Workbook test scenarios** for surprise-case prompts. With R002, Livon Serum 100 ml is out of stock. Try asking for two boxes, changing a quantity, reporting an incorrect delivery, or asking for a callback. When asked for a specific callback time, give “tomorrow at 5:30 PM” and confirm it.

Without a key, use **Typed** to run the same order controller with local parsing. For reliable typed rehearsal, the wording above or explicit SKUs such as `P002` work well. The local parser covers the supplied test patterns. Free-form multilingual interpretation requires the configured provider.

### Kannada rehearsal

Select **R015 · Ganesh Daily Needs**. The simulator opens in Kannada. Let the agent finish each reply before recording the next line.

1. ಹೌದು, ನಮ್ಮ ಅಂಗಡಿಯೇ.
2. ಹೌದು, ಮಾತಾಡಿ.
3. ಪ್ಯಾರಾಶೂಟ್ ತೆಂಗಿನ ಎಣ್ಣೆ, ಇನ್ನೂರು ಎಂಎಲ್‌ನ ಆರು ಬಾಟಲಿ ಕಳುಹಿಸಿ.
4. Saffola Active. ಒಂದು ಲೀಟರ್ ಪ್ಯಾಕ್. ಎರಡು ಬೇಕು.
5. ಆರ್ಡರ್ ಓದಿ ಹೇಳಿ.
6. ಹೌದು, ಆರ್ಡರ್ ಮಾಡಿ.

The Kannada recorded-audio rehearsal saved one ₹816 order for R015 and D002. Kannada replies took 4.76–9.27 seconds to become available in that run. The browser records Kannada audio as 16 kHz mono WAV for transcription.

The `--language kn --order` check works with either configured recognizer. A browser-microphone comparison on the same utterances is still needed.

The all-language synthetic check recovered Parachute 200 ml and six units in each workbook language and English using Sarvam. A separate recorded-audio run verified the Hindi-to-English switch and saved the expected ₹816 order. The other regional checks cover one utterance per locale.

## Verification

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Tests cover the 19 workbook scenarios, workbook import and eligibility, pack-volume conversion, larger packs and prices, review correction, stale approval, competing orders, provider failure, and recorded proof of voice playback with fake provider responses. Browser and HTTP checks confirmed the typed ₹816 order. On 9 December 2026, the live OpenRouter check passed in Hindi and English. The separate recorded-audio order switched from Hindi to English, saved ₹816 once, and allocated both stock lines. Six turns took 3.19–8.79 seconds from audio submission to reply audio being available. The Hindi greeting also completed playback in the browser. Testing an actual microphone in the demo room, additional regional languages, and full call cost remains open. The local HTTP server is designed for a single evaluator. Production concurrency and telephony are covered in the HLD.
