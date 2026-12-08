# Amazon India Customer Support — Self-Hosted AI Voice Agent

Reference implementation of a self-hosted, open-source AI Voice Agent designed for Amazon India customer support workflows (Inquiry, Complaint, Appointment, and Human Callback escalation).

## 6-Layer Architecture

1. **Telephony / SIP Gateway**: Asterisk / LiveKit SIP trunking for inbound and outbound PSTN/VoIP calls.
2. **Real-Time Orchestration**: Pipecat pipeline managing audio frames, turn detection, VAD, and barge-in.
3. **Speech-to-Text (STT)**: Faster-Whisper for low-latency multilingual transcription (English, Hindi, Hinglish).
4. **LLM Reasoning & Tool Calling**: Local vLLM serving `Qwen/Qwen3-8B` (OpenAI-compatible API at `http://localhost:8000/v1`) for spoken-only responses and structured tool calls.
5. **Data Persistence & Reporting**: PostgreSQL (`asyncpg` connection pool) for customer profiles, call logs, and human callback queues, paired with atomic Excel export (`Amazon_Support_Master.xlsx`).
6. **Text-to-Speech (TTS)**: Kokoro / Piper TTS for natural, low-latency voice synthesis.

## Repository Layout

- `db/` — PostgreSQL schema (`schema.sql`), async database layer (`database.py`), and 5-tab Excel exporter (`export_excel.py`).
- `llm/` — OpenAI-compatible tool schemas (`tools_schema.json`) and CLI text simulator (`text_simulator.py`).
- `voice/` — Placeholder for telephony, Pipecat, STT, and TTS modules.

## Setup & Usage

### 1. Create Virtual Environment & Install Dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Initialize PostgreSQL Database

Ensure PostgreSQL is running and apply `db/schema.sql`:

```powershell
psql -U postgres -d amazon_voice_db -f db/schema.sql
```

Optionally configure `DATABASE_URL` (defaults to `postgresql://postgres:postgres@localhost:5432/amazon_voice_db`).

### 3. Run the LLM Text Simulator

Start a local vLLM server for `Qwen/Qwen3-8B` on port `8000`, then run:

```powershell
python -m llm.text_simulator
```
