"""One synchronous, client-held Gemini conversation. No tool execution."""

from time import sleep
from types import TracebackType
from typing import Any, Self

from google import genai
from google.genai import interactions, types
# In 3.12 the Interactions exceptions are separate from google.genai.errors.
from google.genai import _interactions as sdk_errors
from pydantic import BaseModel, ValidationError

from app.agent.budget import MAX_RETRIES, TIMEOUT_SECONDS, InvestigationBudget
from app.config import LLMSettings


class GeminiError(Exception):
    """Only fixed, safe messages cross the SDK boundary."""


def _failure(error: sdk_errors.APIError) -> str:
    if isinstance(error, sdk_errors.APITimeoutError) or error.status_code in (408, 504):
        return "timeout"
    if isinstance(error, sdk_errors.APIConnectionError):
        return "connection failure"
    if isinstance(error, sdk_errors.APIResponseValidationError):
        return "invalid response"
    if error.status_code in (401, 403) or "API_KEY_INVALID" in str(error.body):
        return "authentication or permission failure"
    if error.status_code == 429:
        return "rate limit or quota exhausted"
    if error.status_code in (500, 502, 503):
        return "temporary provider failure"
    return "request rejected"


def _retry_delay(error: sdk_errors.APIError, attempt: int, limit: int) -> int | None:
    if isinstance(error, sdk_errors.APIConnectionError):
        return 2**attempt
    if not isinstance(error, sdk_errors.APIStatusError) or error.status_code not in (
        408, 500, 502, 503, 504,
    ):
        return None
    # Don't retry early if the requested delay is too long or unrecognized.
    delay = error.response.headers.get("retry-after")
    if delay is None:
        return 2**attempt
    if delay.isdecimal() and len(delay) <= 3 and int(delay) <= limit:
        return int(delay)
    return None


class Gemini:
    def __init__(
        self, settings: LLMSettings | None = None,
        *, tools: list[interactions.FunctionParam] | None = None,
        budget: InvestigationBudget | None = None,
    ) -> None:
        self._budget = budget
        self._settings = settings
        self._client: genai.Client | None = None
        self._tools = tools or []
        self._history: list[dict[str, Any]] = []
        self._pending: dict[str, str] = {}
        self.usage: interactions.Usage | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._history.clear()
        self._pending.clear()
        if self._client is not None:
            self._client.close()
            self._client = None

    def _connect(self, settings: LLMSettings) -> genai.Client:
        if settings.gemini_api_key is None:
            raise GeminiError("missing Gemini credential")
        if self._client is None:
            self._client = genai.Client(
                api_key=settings.gemini_api_key.get_secret_value(),
                vertexai=False,
                http_options=types.HttpOptions(
                    timeout=settings.llm_timeout_seconds * 1000,
                    client_args={"follow_redirects": False} if self._budget else None,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        return self._client

    def _request(self, **options: Any) -> interactions.Interaction:
        self.usage = None
        try:
            if self._settings is None:
                self._settings = LLMSettings()
            settings = self._settings
            if self._budget is not None:
                settings = settings.model_copy(update={
                    "llm_timeout_seconds": TIMEOUT_SECONDS,
                    "llm_max_retries": min(MAX_RETRIES, settings.llm_max_retries),
                })
            client = self._connect(settings)
        except (ValueError, TypeError, OSError):
            raise GeminiError("invalid Gemini configuration") from None

        # SDK 3.12 wraps transport errors before its HTTP retry classifier.
        # Use one budget for both kinds of failure, including mixed failures.
        for attempt in range(settings.llm_max_retries + 1):
            try:
                if self._budget is not None:
                    self._budget.attempt()
                response = client.interactions.create(
                    model=settings.gemini_model, store=False,
                    automatic_continuation=False, **options,
                )
                break
            except sdk_errors.APIError as error:
                delay = _retry_delay(error, attempt, settings.llm_timeout_seconds)
                if delay is None or attempt == settings.llm_max_retries:
                    raise GeminiError(_failure(error)) from None
                if self._budget is not None:
                    self._budget.check_attempt()
                sleep(delay)
            except (ValueError, TypeError, OSError):
                raise GeminiError("invalid request or response") from None

        if not isinstance(response, interactions.Interaction):
            raise GeminiError("invalid response")
        self.usage = response.usage
        if response.errors or any(getattr(step, "error", None) for step in response.steps or []):
            raise GeminiError("refused or failed response")
        if response.status not in ("completed", "requires_action") or not response.steps:
            raise GeminiError("incomplete or blocked response")
        return response

    def send(
        self, message: str | dict[str, str],
    ) -> str | tuple[interactions.FunctionCallStep, ...]:
        """Send user text or one manually supplied result per pending call ID."""
        history = self._history.copy()
        if isinstance(message, str):
            if self._pending or not message.strip():
                raise GeminiError("expected nonblank text or pending results")
            history.append({"type": "user_input", "content": [{"type": "text", "text": message}]})
        else:
            if not self._pending or message.keys() != self._pending.keys():
                raise GeminiError("unmatched function results")
            for call_id, name in self._pending.items():
                history.append({
                    "type": "function_result", "call_id": call_id,
                    "name": name, "result": message[call_id],
                })

        response = self._request(input=history, tools=self._tools)
        calls = tuple(
            step for step in response.steps or [] if isinstance(step, interactions.FunctionCallStep)
        )
        allowed = {tool["name"] for tool in self._tools}
        pending = {call.id: call.name for call in calls}
        if len(pending) != len(calls) or any(
            not call.id.strip() or call.name not in allowed for call in calls
        ):
            raise GeminiError("invalid function call")
        text = response.output_text or ""
        if not calls and (response.status != "completed" or not text.strip()):
            raise GeminiError("missing model output")
        # Replay every step, including opaque thought signatures, without logging it.
        self._history = history + [step.model_dump() for step in response.steps or []]
        self._pending = pending
        return calls or text

    def structured[T: BaseModel](self, prompt: str, schema: type[T]) -> T:
        """Independent request, without tools or conversation history."""
        response = self._request(
            input=prompt,
            response_format={
                "type": "text", "mime_type": "application/json",
                "schema": schema.model_json_schema(),
            },
        )
        if any(step.type == "function_call" for step in response.steps or []):
            raise GeminiError("unexpected function call")
        if response.status != "completed" or not response.output_text:
            raise GeminiError("missing structured output")
        try:
            return schema.model_validate_json(response.output_text)
        except ValidationError:
            raise GeminiError("invalid structured output") from None
