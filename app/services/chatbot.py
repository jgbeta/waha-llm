from __future__ import annotations

from openai import AsyncOpenAI

from app.config import Settings


def create_openai_client(settings: Settings) -> AsyncOpenAI:
    # The SDK retries only retryable failures (connection errors, 408/409/429/5xx) with backoff and
    # honors Retry-After. OPENAI_RETRIES counts total attempts, so the SDK gets one fewer retry.
    return AsyncOpenAI(
        api_key=settings.openai_api_key or "not-used",
        base_url=settings.openai_base_url,
        timeout=settings.openai_timeout_seconds,
        max_retries=max(0, settings.openai_retries - 1),
    )


class ChatbotService:
    def __init__(self, client: AsyncOpenAI, settings: Settings, system_prompt: str) -> None:
        self.client = client
        self.settings = settings
        self.system_prompt = system_prompt

    async def generate_reply(self, chat_id: str, history: list[dict[str, str]], user_text: str) -> str:
        messages = [{"role": "system", "content": self.system_prompt}]
        messages.extend(trim_history(history, self.settings.bot_history_max_messages))
        messages.append({"role": "user", "content": user_text})

        response = await self.client.chat.completions.create(
            model=self.settings.openai_model,
            messages=messages,
            max_tokens=self.settings.openai_max_tokens,
        )
        content = response.choices[0].message.content if response.choices else None
        if not content or not content.strip():
            raise RuntimeError("OpenAI returned an empty reply")
        return content.strip()


def trim_history(messages: list[dict[str, str]], max_messages: int) -> list[dict[str, str]]:
    clean = [
        {"role": item["role"], "content": item["content"]}
        for item in messages
        if item.get("role") in {"user", "assistant"} and isinstance(item.get("content"), str)
    ]
    return clean[-max_messages:]
