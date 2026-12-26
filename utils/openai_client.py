"""OpenAI-SDK client for an OpenAI-compatible chat completions endpoint (Z.AI by default)."""

from config import (
    LLM_TIMEOUT_S,
    MAX_NEW_TOKENS,
    MODEL_NAME,
    TEMPERATURE,
    ZAI_API_KEY,
    ZAI_BASE_URL,
)


class LLMError(ValueError):
    """A model call failed in a way the caller can show to the user."""


class LLMRateLimitError(LLMError):
    """The provider refused the call: too many requests, or the key's quota is used up."""


class OpenAIClient:
    def __init__(self):
        if not ZAI_API_KEY:
            raise LLMError("ZAI_API_KEY is not set. Add it to the .env file (get a key at https://z.ai).")
        from openai import OpenAI  # imported on first use: it is most of the app's cold start

        self.client = OpenAI(
            api_key=ZAI_API_KEY, base_url=ZAI_BASE_URL, timeout=LLM_TIMEOUT_S, max_retries=2
        )
        self.model = MODEL_NAME

    def generate_text(
        self,
        prompt: str,
        max_tokens: int = MAX_NEW_TOKENS,
        temperature: float = TEMPERATURE,
    ) -> str:
        import openai

        messages = [{"role": "user", "content": prompt}]

        try:
            response = self.client.chat.completions.create(
                model=self.model, messages=messages, max_tokens=max_tokens, temperature=temperature
            )
        except openai.AuthenticationError as exc:
            raise LLMError("The model provider rejected the API key. Check ZAI_API_KEY.") from exc
        except openai.RateLimitError as exc:
            raise LLMRateLimitError(
                "The model provider is rate limiting this app's API key. Wait a minute and try again."
            ) from exc
        except openai.NotFoundError as exc:
            raise LLMError(f"Model '{self.model}' was not found. Check MODEL_NAME.") from exc
        except openai.APITimeoutError as exc:
            raise LLMError("The model timed out. Please try again.") from exc
        except openai.APIError as exc:
            raise LLMError(f"The model API returned an error: {exc.__class__.__name__}.") from exc

        content = response.choices[0].message.content if response.choices else None
        if not content or not content.strip():
            raise LLMError("The model returned an empty response.")
        return content


_client = None


def get_client() -> OpenAIClient:
    global _client
    if _client is None:
        _client = OpenAIClient()
    return _client
