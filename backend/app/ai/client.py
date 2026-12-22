import asyncio
from typing import Any, Dict, Optional
from openai import AsyncOpenAI
from app.core.config import settings
from app.core.logging_config import logger

HF_BASE_URL = "https://router.huggingface.co/v1"


class AIUnavailableError(RuntimeError):
    """No AI provider produced a usable answer.

    Callers must fall back to something built only from the user's own data, or
    report the failure. Placeholder text must never reach an application.
    """


class AIClient:
    """Text generation through the provider named in settings.AI_PROVIDER.

    Gemini uses the Google GenAI SDK. OpenAI and Hugging Face both speak the
    OpenAI chat-completions protocol.
    """

    def __init__(self):
        self._provider = (settings.AI_PROVIDER or "gemini").lower()
        self._chat_client: Optional[AsyncOpenAI] = None
        self._gemini_client: Any = None
        self._model = ""

        if self._provider == "gemini":
            key = (settings.GEMINI_API_KEY or "").strip()
            self._model = settings.GEMINI_MODEL
            if key:
                try:
                    from google import genai
                    self._gemini_client = genai.Client(api_key=key)
                except Exception as e:
                    logger.warning(f"Could not initialize the Gemini client: {e}")
        elif self._provider == "openai":
            key = (settings.OPENAI_API_KEY or "").strip()
            self._model = settings.OPENAI_MODEL
            if key:
                self._chat_client = AsyncOpenAI(
                    api_key=key,
                    # An unset GitHub secret arrives as "", not as missing.
                    base_url=settings.OPENAI_BASE_URL or "https://api.openai.com/v1",
                )
        elif self._provider == "huggingface":
            key = (settings.HF_API_TOKEN or "").strip()
            self._model = settings.HF_LLM_MODEL
            if key:
                self._chat_client = AsyncOpenAI(api_key=key, base_url=HF_BASE_URL)
        else:
            logger.warning(f"Unknown AI_PROVIDER '{self._provider}'; AI text generation is off.")

    @property
    def is_configured(self) -> bool:
        return bool(self._gemini_client or self._chat_client)

    async def generate_chat_completion(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        response_format_json: bool = False,
    ) -> str:
        """Return the model's answer, or raise AIUnavailableError."""
        if not self.is_configured:
            raise AIUnavailableError(f"AI provider '{self._provider}' is not configured")
        try:
            if self._gemini_client:
                text = await self._generate_gemini(
                    system_prompt, user_prompt, temperature, response_format_json
                )
            else:
                text = await self._generate_chat(
                    system_prompt, user_prompt, temperature, response_format_json
                )
        except Exception as e:
            logger.warning(f"{self._provider} text generation failed: {e}")
            raise AIUnavailableError(f"{self._provider} request failed") from e
        if not text.strip():
            raise AIUnavailableError(f"{self._provider} returned an empty answer")
        return text

    async def _generate_gemini(self, system: str, user: str, temperature: float, as_json: bool) -> str:
        config: Dict[str, Any] = {"system_instruction": system, "temperature": temperature}
        if as_json:
            config["response_mime_type"] = "application/json"
        # The SDK call blocks, so keep it off the event loop.
        response = await asyncio.to_thread(
            self._gemini_client.models.generate_content,
            model=self._model, contents=user, config=config,
        )
        return response.text or ""

    async def _generate_chat(self, system: str, user: str, temperature: float, as_json: bool) -> str:
        kwargs: Dict[str, Any] = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
        }
        if as_json:
            kwargs["response_format"] = {"type": "json_object"}
        response = await self._chat_client.chat.completions.create(**kwargs)
        return response.choices[0].message.content or ""


ai_client = AIClient()
