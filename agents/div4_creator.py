import json
import random
import re
from typing import Dict, Any, Optional
from loguru import logger
from core.llm_router import LLMRouter


TONE_VARIATIONS = [
    "Santai & Sarkas Ringan (relatable obrolan tongkrongan ngopi, nyentil kebiasaan FOMO tanpa menggurui)",
    "Storytelling Kejadian Sehari-hari (cerita potongan momen Siska dan Zaskia saat mantau market atau evaluasi jurnal)",
    "Analitis Tajam & Tenang (fokus membedah mekanika likuiditas, probabilitas, dan disiplin risk management secara lugas)",
]

FORBIDDEN_PATTERNS = [
    r"\$\s*\d+",
    r"\brp\.?\s*\d+",
    r"\busdt\s*\d+|\d+\s*usdt\b",
    r"https?://|www\.",
    r"\b(join vip|grup sinyal|titip dana|pasti profit|auto cuan)\b",
]


class ContentCreatorAgent:
    """
    Divisi 4: Agen Content Creator (Siska & Zaskia Engine).
    - Dual-Persona: Siska (ekspresif, jujur, relatable) & Zaskia (kalem, rasional, analitis).
    - Menyuntikkan Random Tone Seed untuk mencegah pola kalimat repetitif / shadowban.
    - Dilengkapi filter Regex Python (0 AI) sebelum masuk ke QC.
    """

    def __init__(self, llm_router: LLMRouter):
        self.llm = llm_router

    def _passes_regex_guardrail(self, text_block: str) -> tuple[bool, str]:
        for pattern in FORBIDDEN_PATTERNS:
            if re.search(pattern, text_block, flags=re.IGNORECASE):
                return False, f"Melanggar aturan konten (pola terdeteksi: {pattern})"
        return True, "OK"

    async def create_content_package(
        self,
        trigger_context: str,
        revision_note: Optional[str] = None,
    ) -> Dict[str, Any]:
        selected_tone = random.choice(TONE_VARIATIONS)

        system_prompt = (
            "Kamu adalah Creative Director untuk brand edukasi kripto Gen Z 'Cryptone' (akun Threads: cryptone.world & X). "
            "Karakter utama kita ada dua:\n"
            "1. Siska: ekspresif, spontan, jujur soal emosi & struggle trader ritel.\n"
            "2. Zaskia: kalem, rasional, membumi, selalu mengembalikan diskusi ke manajemen risiko & probabilitas.\n\n"
            "ATURAN MUTLAK:\n"
            "- DILARANG flexing PnL, dilarang menyebut nominal uang ($ atau Rp), dilarang memakai chart teknikal rumit, "
            "dilarang menaruh link, dan dilarang jualan sinyal.\n"
            "- Bahasa Indonesia Gen Z yang natural, mengalir, tidak kaku seperti terjemahan, dan tidak spam hashtag.\n"
            "- Hasilkan juga 'visual_prompt' untuk foto gaya DSLR 1:1 menampilkan Siska (rambut bergelombang dengan jepit rambut pink bentuk huruf C) "
            "dan Zaskia (berkacamata, rambut rapi) dengan nuansa minimalis Gen Z.\n\n"
            "Balas HANYA dalam JSON valid dengan kunci:\n"
            '{"topic_slug": str, "draft_x": str, "draft_threads": str, "visual_prompt": str}'
        )

        revision_block = f"\nCATATAN REVISI DARI CEO: {revision_note}\n" if revision_note else ""
        user_prompt = (
            f"Buat paket konten edukasi berdasarkan pemicu berikut:\n"
            f"- Konteks: {trigger_context}\n"
            f"- Gaya Penyampaian (Tone Seed): {selected_tone}\n"
            f"{revision_block}\n"
            "Pastikan 'draft_x' ringkas dan punchy (maks 260 karakter), sedangkan 'draft_threads' berupa dialog singkat "
            "atau narasi mikro antara Siska dan Zaskia yang memicu diskusi sehat."
        )

        raw = await self.llm.generate_reasoning(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            json_mode=True,
            temperature=0.65,
        )

        if not raw:
            return {"valid": False, "reason": "LLM_CREATOR_FAILED"}

        try:
            pkg = json.loads(raw)
        except json.JSONDecodeError:
            return {"valid": False, "reason": "INVALID_CREATOR_JSON"}

        combined_text = f"{pkg.get('draft_x', '')}\n{pkg.get('draft_threads', '')}"
        passed, regex_reason = self._passes_regex_guardrail(combined_text)
        if not passed:
            logger.warning(f"[CREATOR REGEX] Draf ditolak filter 0-AI: {regex_reason}")
            return {"valid": False, "reason": regex_reason}

        return {
            "valid": True,
            "topic_slug": str(pkg.get("topic_slug", "psikologi-trading")).strip(),
            "tone_used": selected_tone.split("(")[0].strip(),
            "draft_x": str(pkg.get("draft_x", "")).strip(),
            "draft_threads": str(pkg.get("draft_threads", "")).strip(),
            "visual_prompt": str(pkg.get("visual_prompt", "")).strip(),
        }
