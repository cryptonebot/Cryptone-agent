import asyncio
from typing import Optional
from google import genai
from google.genai import types
from groq import AsyncGroq
from loguru import logger
from config.settings import settings


class LLMRouter:
    """
    Router Otak AI (Gemini & Groq) dengan Timeout 10 Detik & Auto-Fallback.
    - Penalaran & Kreatif: Gemini utama -> fallback ke Groq.
    - Audit Cepat & QC: Groq utama -> fallback ke Gemini.
    - Jika keduanya gagal/timeout saat audit trading, mengembalikan None (Safety Auto-Abort).
    """

    def __init__(self, timeout_seconds: float = 10.0):
        self.timeout_seconds = timeout_seconds
        self.gemini_client = genai.Client(api_key=settings.GEMINI_API_KEY)
        self.groq_client = AsyncGroq(api_key=settings.GROQ_API_KEY)

    async def _call_gemini(
        self,
        system_prompt: str,
        user_prompt: str,
        json_mode: bool = False,
        temperature: float = 0.3,
    ) -> str:
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=temperature,
            response_mime_type="application/json" if json_mode else "text/plain",
        )
        response = await asyncio.wait_for(
            self.gemini_client.aio.models.generate_content(
                model=settings.GEMINI_REASONING_MODEL,
                contents=user_prompt,
                config=config,
            ),
            timeout=self.timeout_seconds,
        )
        text = response.text or ""
        if not text.strip():
            raise ValueError("Respons Gemini kosong")
        return text.strip()

    async def _call_groq(
        self,
        system_prompt: str,
        user_prompt: str,
        json_mode: bool = False,
        temperature: float = 0.2,
    ) -> str:
        kwargs = {
            "model": settings.GROQ_FAST_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        response = await asyncio.wait_for(
            self.groq_client.chat.completions.create(**kwargs),
            timeout=self.timeout_seconds,
        )
        text = response.choices[0].message.content or ""
        if not text.strip():
            raise ValueError("Respons Groq kosong")
        return text.strip()

    async def generate_reasoning(
        self,
        system_prompt: str,
        user_prompt: str,
        json_mode: bool = False,
        temperature: float = 0.3,
    ) -> Optional[str]:
        """Utama: Gemini -> Fallback: Groq. Mengembalikan None jika keduanya gagal/timeout."""
        try:
            return await self._call_gemini(system_prompt, user_prompt, json_mode, temperature)
        except Exception as exc:
            logger.warning(f"[LLM ROUTER] Gemini gagal/timeout ({exc}), beralih ke Groq...")

        try:
            return await self._call_groq(system_prompt, user_prompt, json_mode, temperature)
        except Exception as exc:
            logger.error(f"[LLM ROUTER] Groq fallback juga gagal ({exc}). Mengembalikan None (Abort).")
            return None

    async def generate_fast(
        self,
        system_prompt: str,
        user_prompt: str,
        json_mode: bool = False,
        temperature: float = 0.2,
    ) -> Optional[str]:
        """Utama: Groq -> Fallback: Gemini (untuk audit QC cepat & obrolan ringan)."""
        try:
            return await self._call_groq(system_prompt, user_prompt, json_mode, temperature)
        except Exception as exc:
            logger.warning(f"[LLM ROUTER] Groq gagal/timeout ({exc}), beralih ke Gemini...")

        try:
            return await self._call_gemini(system_prompt, user_prompt, json_mode, temperature)
        except Exception as exc:
            logger.error(f"[LLM ROUTER] Gemini fallback juga gagal ({exc}).")
            return None
