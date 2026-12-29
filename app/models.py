"""Chat and embedding models: built from config, masked, priced, budget-guarded, recorded.

Both models come from ``provider:model`` strings through LangChain's
``init_chat_model`` / ``init_embeddings`` (FR-23). Installed providers are
``openai``, ``anthropic`` (chat only) and ``google_genai``. Set a ``*_BASE_URL``
with an ``openai:`` model to use any OpenAI-compatible server.

Every outgoing text (prompts, message contents, embedding inputs) goes through
:func:`app.masking.mask_secrets` here, so callers never mask (FR-9, NFR-4).

Every call checks the daily budget first (FR-22), and is then appended to
``agent_events`` as ``llm.call`` / ``embedding.call`` with tokens and a cost
from ``MODEL_PRICES`` (FR-20, FR-29). Unpriced models are rejected when the
settings load, so nothing starts with an unmetered model (AC-23).

Configuration samples (``.env``; prices are USD per 1M tokens [input, output])::

    # OpenAI (the default; both models are already priced)
    CHAT_MODEL=openai:gpt-4o-mini
    CHAT_API_KEY=sk-...
    EMBEDDING_MODEL=openai:text-embedding-3-large
    EMBEDDING_API_KEY=sk-...

    # Anthropic chat (no embeddings: keep an OpenAI or Gemini embedding model)
    CHAT_MODEL=anthropic:claude-sonnet-5-5
    CHAT_API_KEY=sk-ant-...
    MODEL_PRICES={"anthropic:claude-sonnet-5-5": [3, 15]}

    # Gemini chat and embeddings (EMBEDDING_DIMENSIONS becomes output_dimensionality)
    CHAT_MODEL=google_genai:gemini-2.5-flash
    CHAT_API_KEY=AIza...
    EMBEDDING_MODEL=google_genai:gemini-embedding-001
    EMBEDDING_API_KEY=AIza...
    MODEL_PRICES={"google_genai:gemini-2.5-flash": [0.3, 2.5],
                  "google_genai:gemini-embedding-001": [0.15, 0]}

    # Self-hosted OpenAI-compatible server (Ollama shown; vLLM, LM Studio and
    # LiteLLM work the same way). Price 0 is valid.
    CHAT_MODEL=openai:qwen2.5-coder:14b
    CHAT_BASE_URL=http://localhost:11434/v1
    CHAT_API_KEY=ollama
    EMBEDDING_MODEL=openai:nomic-embed-text
    EMBEDDING_BASE_URL=http://localhost:11434/v1
    EMBEDDING_API_KEY=ollama
    EMBEDDING_REQUEST_DIMENSIONS=false
    EMBEDDING_DIMENSIONS=768
    MODEL_PRICES={"openai:qwen2.5-coder:14b": [0, 0], "openai:nomic-embed-text": [0, 0]}

Mix freely: chat and embedding settings are independent. Write MODEL_PRICES on a
single line in a real ``.env``. Changing EMBEDDING_DIMENSIONS needs a fresh
``code_chunks`` table; the startup schema check refuses a size mismatch.

Manual check::

    docker compose up -d db redis
    uv run python -m app.models chat "Say hello"       # reply, tokens, cost
    uv run python -m app.models embed "def foo(): pass" # vector length 256
    uv run python -m app.events tail                  # llm.call, embedding.call
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Sequence
from typing import Any

import asyncpg
from langchain.chat_models import init_chat_model
from langchain.embeddings import init_embeddings
from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, convert_to_messages
from langchain_core.prompt_values import PromptValue

from app.budget import BudgetExceeded, require_budget
from app.config import ConfigError, Settings, load_settings
from app.db import apply_schema, connect
from app.events import record_event, redact
from app.masking import mask_secrets

# Name of the "return this many dimensions" parameter per embedding provider.
_DIMENSIONS_PARAM = {"google_genai": "output_dimensionality"}


class EmbeddingSizeError(RuntimeError):
    """The embedding model returned vectors of a size other than EMBEDDING_DIMENSIONS."""


def _provider(model: str) -> str:
    return model.split(":", 1)[0] if ":" in model else "openai"


def _connection_kwargs(api_key: Any, base_url: str | None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if api_key is not None:
        kwargs["api_key"] = api_key.get_secret_value()
    if base_url:
        kwargs["base_url"] = base_url
    return kwargs


def build_chat_model(settings: Settings) -> BaseChatModel:
    return init_chat_model(
        settings.chat_model,
        **_connection_kwargs(settings.chat_api_key, settings.chat_base_url),
    )


def build_embeddings(settings: Settings) -> Embeddings:
    provider = _provider(settings.embedding_model)
    kwargs = _connection_kwargs(settings.embedding_api_key, settings.embedding_base_url)
    if settings.embedding_request_dimensions:
        kwargs[_DIMENSIONS_PARAM.get(provider, "dimensions")] = settings.embedding_dimensions
    if provider == "openai":
        # Send plain text: no tiktoken download, and OpenAI-compatible servers
        # do not accept token-id arrays.
        # ponytail: no client-side chunking of over-long inputs; the chunker keeps them small.
        kwargs["check_embedding_ctx_length"] = False
    return init_embeddings(settings.embedding_model, **kwargs)


def _mask_content(content: str | list[Any]) -> str | list[Any]:
    if isinstance(content, str):
        return mask_secrets(content)
    return [
        mask_secrets(block) if isinstance(block, str)
        else {**block, "text": mask_secrets(block["text"])}
        if isinstance(block, dict) and isinstance(block.get("text"), str)
        else block
        for block in content
    ]


def mask_messages(messages: LanguageModelInput) -> list[BaseMessage]:
    """Any chat input as messages whose text content is masked (FR-9).

    ponytail: tool-call arguments are not masked; they come from model output,
    which was produced from masked input.
    """
    if isinstance(messages, str):
        messages = [HumanMessage(messages)]
    elif isinstance(messages, PromptValue):
        messages = messages.to_messages()
    return [
        message.model_copy(update={"content": _mask_content(message.content)})
        for message in convert_to_messages(messages)
    ]


def cost_usd(settings: Settings, model: str, tokens_in: int, tokens_out: int) -> float:
    price_in, price_out = settings.model_prices[model]
    return (tokens_in * price_in + tokens_out * price_out) / 1_000_000


class Models:
    """The configured chat and embedding models behind the budget guard and the ledger."""

    def __init__(
        self,
        settings: Settings,
        conn: asyncpg.Connection,
        chat_model: BaseChatModel | None = None,
        embeddings: Embeddings | None = None,
    ) -> None:
        self.settings = settings
        self.conn = conn
        self.chat_model = chat_model or build_chat_model(settings)
        # Built on first embed(): reviews make chat calls only (DECISION-e2c20be7),
        # so a missing embedding key must not stop them.
        self.embeddings = embeddings

    async def chat(
        self,
        messages: LanguageModelInput,
        *,
        project: str,
        review_id: int | None = None,
        agent: str | None = None,
        detail: dict[str, object] | None = None,
    ) -> AIMessage:
        """One masked, budget-checked, recorded chat call; ``detail`` (for
        example the prompt version) is stored on its ``llm.call`` event."""
        await require_budget(self.conn, self.settings.daily_budget_usd)
        model = self.settings.chat_model
        started = time.monotonic()
        try:
            reply = await self.chat_model.ainvoke(mask_messages(messages))
        except asyncio.CancelledError:
            # A caller's timeout cancels with CancelledError, which is not an
            # Exception, so the branch below would silently drop the attempt
            # from the ledger (FR-20). The shield lets the write finish; a
            # second cancellation may cost the row but must not eat the raise.
            try:
                await asyncio.shield(self._record("llm.call", model, project, review_id,
                                                  agent, started, outcome="error: cancelled",
                                                  detail=detail))
            except asyncio.CancelledError:
                pass
            raise
        except Exception as exc:
            await self._record("llm.call", model, project, review_id, agent, started,
                               outcome=f"error: {exc}", detail=detail)
            raise
        usage = reply.usage_metadata or {}
        await self._record("llm.call", model, project, review_id, agent, started,
                           tokens_in=usage.get("input_tokens", 0),
                           tokens_out=usage.get("output_tokens", 0), detail=detail)
        return reply

    async def embed(
        self,
        texts: Sequence[str],
        *,
        project: str,
        review_id: int | None = None,
        agent: str | None = None,
    ) -> list[list[float]]:
        await require_budget(self.conn, self.settings.daily_budget_usd)
        texts = [mask_secrets(text) for text in texts]
        model = self.settings.embedding_model
        # ponytail: LangChain embeddings do not report usage, so tokens are
        # estimated at 4 characters each; read provider usage if costs drift.
        tokens_in = sum(len(text) for text in texts) // 4 + len(texts)
        started = time.monotonic()
        try:
            if self.embeddings is None:
                self.embeddings = build_embeddings(self.settings)
            vectors = await self.embeddings.aembed_documents(texts)
        except Exception as exc:
            await self._record("embedding.call", model, project, review_id, agent, started,
                               outcome=f"error: {exc}")
            raise
        expected = self.settings.embedding_dimensions
        wrong = sorted({len(v) for v in vectors if len(v) != expected})
        outcome = (
            f"error: embedding size {wrong[0]} returned, EMBEDDING_DIMENSIONS is {expected}"
            if wrong
            else "ok"
        )
        await self._record("embedding.call", model, project, review_id, agent, started,
                           tokens_in=tokens_in, tokens_out=0, outcome=outcome)
        if wrong:
            raise EmbeddingSizeError(outcome.removeprefix("error: "))
        return vectors

    async def _record(
        self,
        type: str,
        model: str,
        project: str,
        review_id: int | None,
        agent: str | None,
        started: float,
        *,
        tokens_in: int = 0,
        tokens_out: int = 0,
        outcome: str = "ok",
        detail: dict[str, object] | None = None,
    ) -> None:
        await record_event(
            self.conn,
            project=project,
            type=type,
            review_id=review_id,
            agent=agent,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost_usd(self.settings, model, tokens_in, tokens_out),
            latency_ms=round((time.monotonic() - started) * 1000),
            outcome=outcome,
            detail=detail,
        )


async def _run(args: argparse.Namespace, settings: Settings) -> None:
    conn = await connect(settings)
    try:
        # A fresh database works without a separate `python -m app.db` first.
        await apply_schema(conn, settings.embedding_dimensions)
        models = Models(settings, conn)
        if args.command == "chat":
            reply = await models.chat(args.text, project="cli", agent="cli")
            usage = reply.usage_metadata or {}
            tokens_in = usage.get("input_tokens", 0)
            tokens_out = usage.get("output_tokens", 0)
            cost = cost_usd(settings, settings.chat_model, tokens_in, tokens_out)
            print(reply.text)
            print(f"[{settings.chat_model}] tokens in {tokens_in}, out {tokens_out},"
                  f" cost ${cost:.6f}")
        else:
            [vector] = await models.embed([args.text], project="cli", agent="cli")
            print(f"[{settings.embedding_model}] vector length {len(vector)}")
    finally:
        await conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.models", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("chat", help="send one prompt to CHAT_MODEL").add_argument("text")
    commands.add_parser("embed", help="embed one text with EMBEDDING_MODEL").add_argument("text")
    args = parser.parse_args(argv)
    try:
        asyncio.run(_run(args, load_settings()))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    except BudgetExceeded as exc:
        print(f"blocked: {exc}", file=sys.stderr)
        return 1
    except (OSError, asyncpg.PostgresError) as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # provider/SDK errors: one line, not a traceback
        print(f"model error: {redact(str(exc))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
