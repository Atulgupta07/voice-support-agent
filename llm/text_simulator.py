"""Async CLI text simulator for the Amazon India AI Voice Agent."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional
from uuid import UUID

from openai import AsyncOpenAI

from db.database import VoiceDatabase
from db.export_excel import export_master_workbook

DEFAULT_VLLM_BASE_URL = "http://localhost:8000/v1"
DEFAULT_MODEL_NAME = "Qwen/Qwen3-8B"
TOOLS_SCHEMA_PATH = Path(__file__).resolve().parent / "tools_schema.json"

SYSTEM_PROMPT = """You are Priya, an AI customer support voice assistant for Amazon India.
Follow these strict voice-agent rules on every turn:
1. Respond with spoken-only sentences: 1 to 3 short, natural sentences maximum.
2. Never use markdown, bullet points, numbered lists, asterisks, backticks, or emojis.
3. Match the caller's language naturally: reply in English, Hindi (Devanagari or Roman), or Hinglish depending on how the caller speaks.
4. Ask one clear question at a time when gathering missing details such as caller name, order ID, or callback time slot.
5. Call save_call_profile as soon as you have the caller's name, call purpose (Inquiry, Complaint, or Appointment), and issue summary.
6. Call schedule_human_callback whenever the caller asks for a human specialist or agrees to a callback slot, ensuring caller_name, requested_slot, and escalation_reason are captured."""


def load_tools_schema(schema_path: Path = TOOLS_SCHEMA_PATH) -> list[dict[str, Any]]:
    """Load OpenAI-compatible tool definitions from tools_schema.json."""
    with schema_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def sanitize_spoken_response(text: str) -> str:
    """Strip accidental markdown formatting or extra whitespace for TTS-ready output."""
    cleaned = re.sub(r"[*_`#>]+", "", text or "")
    cleaned = re.sub(r"^\s*[-•\d.]+\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


class VoiceAgentBrain:
    """Async conversational orchestrator connecting Qwen3-8B via vLLM to VoiceDatabase."""

    def __init__(
        self,
        phone_number: str = "+919876543210",
        preferred_language: str = "English",
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        db: Optional[VoiceDatabase] = None,
    ) -> None:
        self.phone_number = phone_number
        self.preferred_language = preferred_language
        self.base_url = base_url or os.getenv("VLLM_BASE_URL", DEFAULT_VLLM_BASE_URL)
        self.model = model or os.getenv("VLLM_MODEL", DEFAULT_MODEL_NAME)
        self.api_key = api_key or os.getenv("VLLM_API_KEY", "EMPTY")

        self.client = AsyncOpenAI(base_url=self.base_url, api_key=self.api_key)
        self.db = db or VoiceDatabase()
        self._owns_db = db is None
        self.tools = load_tools_schema()

        self.customer_id: Optional[UUID] = None
        self.call_id: Optional[UUID] = None
        self.call_started_at: float = time.monotonic()
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT}
        ]

    async def start_session(self) -> None:
        """Connect to PostgreSQL and register/increment the caller profile."""
        await self.db.connect()
        self.call_started_at = time.monotonic()
        self.customer_id = await self.db.upsert_customer(
            phone_number=self.phone_number,
            preferred_language=self.preferred_language,
        )

    async def close_session(self) -> None:
        """Close the database pool if owned by this instance."""
        if self._owns_db:
            await self.db.close()

    async def _execute_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Dispatch an LLM tool call to VoiceDatabase."""
        elapsed_sec = max(1, int(time.monotonic() - self.call_started_at))

        if tool_name == "save_call_profile":
            call_id = await self.db.save_call_profile(
                phone_number=self.phone_number,
                caller_name=arguments.get("caller_name"),
                order_id=arguments.get("order_id") or None,
                purpose=arguments.get("purpose", "Inquiry"),
                sub_category=arguments.get("sub_category"),
                issue_summary=arguments.get("issue_summary"),
                needs_human=bool(arguments.get("needs_human", False)),
                call_status="Completed",
                call_duration_sec=elapsed_sec,
                customer_id=self.customer_id,
                preferred_language=self.preferred_language,
            )
            self.call_id = call_id
            return {"status": "saved", "call_id": str(call_id)}

        if tool_name == "schedule_human_callback":
            callback_id = await self.db.schedule_human_callback(
                phone_number=self.phone_number,
                caller_name=arguments.get("caller_name"),
                order_id=arguments.get("order_id") or None,
                requested_slot=arguments.get("requested_slot"),
                escalation_reason=arguments.get("escalation_reason"),
                call_id=self.call_id,
                customer_id=self.customer_id,
            )
            return {"status": "scheduled", "callback_id": str(callback_id)}

        return {"status": "error", "message": f"Unknown tool: {tool_name}"}

    async def handle_user_turn(self, user_text: str) -> str:
        """Process a caller utterance, run any tool calls, and return spoken text."""
        self.messages.append({"role": "user", "content": user_text})

        while True:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=self.messages,
                tools=self.tools,
                tool_choice="auto",
                temperature=0.4,
                max_tokens=220,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            )
            assistant_msg = response.choices[0].message
            tool_calls = assistant_msg.tool_calls or []

            assistant_record: dict[str, Any] = {
                "role": "assistant",
                "content": assistant_msg.content or "",
            }
            if tool_calls:
                assistant_record["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": tc.type,
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in tool_calls
                ]
            self.messages.append(assistant_record)

            if not tool_calls:
                return sanitize_spoken_response(assistant_msg.content or "")

            for tc in tool_calls:
                try:
                    parsed_args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    parsed_args = {}
                result = await self._execute_tool(tc.function.name, parsed_args)
                self.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(result),
                    }
                )

    async def hangup(self) -> Path:
        """Finalize call session and export the master Excel workbook."""
        return await export_master_workbook(db=self.db)


async def run_cli() -> None:
    """Run an interactive terminal simulation of an Amazon India support call."""
    phone = input("Caller phone number [+919876543210]: ").strip() or "+919876543210"
    language = input("Preferred language (English/Hindi/Hinglish) [English]: ").strip() or "English"

    brain = VoiceAgentBrain(phone_number=phone, preferred_language=language)
    await brain.start_session()
    print("\nConnected. Type your message and press Enter. Type 'hangup' to end the call and export Excel.\n")

    try:
        while True:
            user_text = await asyncio.to_thread(input, "Caller: ")
            stripped = user_text.strip()
            if not stripped:
                continue
            if stripped.lower() == "hangup":
                workbook_path = await brain.hangup()
                print(f"Agent: Thank you for calling Amazon India support. Have a great day!")
                print(f"[System] Master workbook exported to: {workbook_path.resolve()}")
                break

            reply = await brain.handle_user_turn(stripped)
            print(f"Agent: {reply}")
    finally:
        await brain.close_session()


if __name__ == "__main__":
    asyncio.run(run_cli())
