"""Запрос к модели через OpenRouter — с инструментами и картинками.

Формат — OpenAI Chat Completions: его OpenRouter понимает для всех моделей,
и сменить модель — строчка в настройках. Стоимость хода берём из ответа
(usage.cost), а не считаем по прайсу: тарифы меняются.
"""
from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field

from ....infrastructure.llm.base import LLMError, post_json
from ....settings import Settings

log = logging.getLogger(__name__)


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str              # JSON строкой — как пришло от модели


@dataclass(slots=True)
class Reply:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    cost_usd: float = 0.0
    model: str = ""
    truncated_empty: bool = False     # упёрлись в потолок, не сказав ни слова
    prompt_tokens: int = 0
    cached_tokens: int = 0            # сколько промпта модель взяла из кэша префикса

    def as_message(self) -> dict:
        """Ответ модели в том виде, в каком он возвращается в историю хода."""
        msg: dict = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            msg["tool_calls"] = [{"id": c.id, "type": "function",
                                  "function": {"name": c.name, "arguments": c.arguments}}
                                 for c in self.tool_calls]
        return msg


def user_message(text: str, images: list[tuple[str, bytes]] | None = None) -> dict:
    """Сообщение собеседника: картинки (фото из переписки) и текст."""
    if not images:
        return {"role": "user", "content": text}
    parts: list[dict] = [{"type": "image_url", "image_url": {
        "url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}} for mime, data in images]
    parts.append({"type": "text", "text": text})
    return {"role": "user", "content": parts}


class AgentLLM:
    def __init__(self, settings: Settings, timeout_s: float = 120.0) -> None:
        self._s = settings
        self._timeout = timeout_s

    @property
    def available(self) -> bool:
        return bool(self._s.llm_api_key)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._s.llm_api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/claude-tg", "X-Title": "claude-tg sassy"}

    async def chat(self, model: str, messages: list[dict], *, tools: list[dict] | None = None,
                   max_tokens: int = 900, temperature: float = 0.8,
                   plugins: list[dict] | None = None, reasoning: str = "off") -> Reply:
        """Один запрос. reasoning — «off» или усилие («low», «medium», «high»).

        Рассуждающие модели (deepseek-v4.1-flash и др.) по умолчанию думают, и
        всё окно ответа уходит в рассуждение: на поиске из 600 токенов 600
        ушли в reasoning, а текст остался пустым. Для переписки и служебного
        рассуждение по умолчанию выключено; упёрлись в потолок с пустым
        текстом — повторяем без него.
        """
        reply = await self._chat(model, messages, tools, max_tokens, temperature, plugins, reasoning)
        if reply.truncated_empty and reasoning != "off":
            log.warning("sassy.agent: reasoning ate the whole answer model=%s, retry without", model)
            again = await self._chat(model, messages, tools, max_tokens, temperature, plugins, "off")
            again.cost_usd += reply.cost_usd
            return again
        return reply

    async def _chat(self, model, messages, tools, max_tokens, temperature, plugins,
                    reasoning) -> Reply:
        if not self.available:
            raise LLMError("ключ OpenRouter не задан (LLM_API_KEY)")
        payload: dict = {"model": model, "messages": messages, "max_tokens": max_tokens,
                         "temperature": temperature, "usage": {"include": True}}
        if tools:
            payload["tools"] = tools
        if plugins:
            payload["plugins"] = plugins
        payload["reasoning"] = ({"enabled": False} if reasoning == "off"
                                else {"effort": reasoning, "exclude": True})
        data = await post_json(f"{self._s.llm_base_url}/chat/completions", payload,
                               self._headers(), timeout=self._timeout)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"неожиданный ответ модели: {str(data)[:200]}") from exc
        calls = [ToolCall(c.get("id") or f"call_{i}", c["function"]["name"],
                          c["function"].get("arguments") or "{}")
                 for i, c in enumerate(msg.get("tool_calls") or []) if c.get("function")]
        usage = data.get("usage") or {}
        finish = data["choices"][0].get("finish_reason")
        content = (msg.get("content") or "").strip()
        details = usage.get("prompt_tokens_details") or {}
        return Reply(content=content, tool_calls=calls,
                     cost_usd=float(usage.get("cost") or 0.0), model=data.get("model") or model,
                     truncated_empty=finish == "length" and not content and not calls,
                     prompt_tokens=int(usage.get("prompt_tokens") or 0),
                     cached_tokens=int(details.get("cached_tokens") or 0))
