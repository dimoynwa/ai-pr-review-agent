"""Model provider contract (FR-20, FR-22, FR-23, FR-29, AC-23, AC-25).

Needs ``docker compose up -d --wait db redis``. Chat and embedding requests go
to an in-process fake OpenAI-compatible server; nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import os
from urllib.parse import urlsplit

import asyncpg
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.prompts import ChatPromptTemplate
from langchain_google_genai import ChatGoogleGenerativeAI, GoogleGenerativeAIEmbeddings

from app.budget import BudgetExceeded
from app.config import ConfigError, Settings, load_settings
from app.db import apply_schema
from app.events import record_event
from app.models import (
    EmbeddingSizeError,
    Models,
    build_chat_model,
    build_embeddings,
    cost_usd,
    main,
    mask_messages,
)
from tests.conftest import REQUIRED_SETTINGS
from tests.fake_openai import FakeOpenAI

ADMIN_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:55432/postgres"
)
TEST_DB = "ai_pr_review_test_models"


async def _recreate_test_database() -> None:
    admin = await asyncpg.connect(ADMIN_URL)
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {TEST_DB}")
    finally:
        await admin.close()


@pytest.fixture
def db_url() -> str:
    asyncio.run(_recreate_test_database())
    return urlsplit(ADMIN_URL)._replace(path=f"/{TEST_DB}").geturl()


@pytest.fixture
def fake():
    with FakeOpenAI() as server:
        yield server


def make_settings(fake: FakeOpenAI | None = None, **overrides: object) -> Settings:
    values: dict[str, object] = {**REQUIRED_SETTINGS}
    if fake is not None:
        values |= {
            "chat_base_url": fake.base_url,
            "chat_api_key": "sk-chat-key",
            "embedding_base_url": fake.base_url,
            "embedding_api_key": "sk-embed-key",
        }
    return Settings(_env_file=None, **(values | overrides))


async def _connect(db_url: str) -> asyncpg.Connection:
    conn = await asyncpg.connect(db_url)
    await apply_schema(conn, 256)
    return conn


async def _events(conn: asyncpg.Connection) -> list[asyncpg.Record]:
    return await conn.fetch(
        "SELECT event_type, project, agent, model, tokens_in, tokens_out,"
        " cost_usd, outcome FROM agent_events ORDER BY ts"
    )


# --- prices (FR-29, AC-23) -------------------------------------------------


def test_default_models_are_priced() -> None:
    settings = make_settings()
    assert settings.model_prices["openai:gpt-4o-mini"] == (0.15, 0.60)
    assert cost_usd(settings, "openai:gpt-4o-mini", 1_000_000, 1_000_000) == pytest.approx(0.75)


def test_unpriced_model_refuses_to_start_naming_it() -> None:
    with pytest.raises(ConfigError, match="anthropic:claude-sonnet-5-5"):
        load_settings(_env_file=None, chat_model="anthropic:claude-sonnet-5-5", **REQUIRED_SETTINGS)


def test_price_zero_is_valid_and_env_prices_merge_with_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EMBEDDING_MODEL", "openai:nomic-embed-text")
    monkeypatch.setenv("MODEL_PRICES", '{"openai:nomic-embed-text": [0, 0]}')
    settings = load_settings(_env_file=None, **REQUIRED_SETTINGS)
    assert settings.model_prices["openai:nomic-embed-text"] == (0, 0)
    assert "openai:gpt-4o-mini" in settings.model_prices


def test_negative_price_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_PRICES", '{"openai:gpt-4o-mini": [-1, 0]}')
    with pytest.raises(ConfigError, match="negative price"):
        load_settings(_env_file=None, **REQUIRED_SETTINGS)


def test_cli_names_unpriced_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in REQUIRED_SETTINGS.items():
        monkeypatch.setenv(name.upper(), value)
    monkeypatch.setenv("CHAT_MODEL", "openai:gpt-unpriced")
    monkeypatch.chdir(os.path.dirname(__file__))  # no .env here
    assert main(["chat", "hi"]) == 2
    assert "openai:gpt-unpriced" in capsys.readouterr().err


# --- providers (FR-23) -----------------------------------------------------


def test_anthropic_and_gemini_chat_models_get_their_own_key() -> None:
    claude = build_chat_model(
        make_settings(chat_model="anthropic:claude-sonnet-5-5", chat_api_key="sk-ant-x",
                      model_prices={"anthropic:claude-sonnet-5-5": (3, 15)})
    )
    assert isinstance(claude, ChatAnthropic)
    assert claude.model == "claude-sonnet-5-5"
    assert claude.anthropic_api_key.get_secret_value() == "sk-ant-x"

    gemini = build_chat_model(
        make_settings(chat_model="google_genai:gemini-2.5-flash", chat_api_key="g-key",
                      model_prices={"google_genai:gemini-2.5-flash": (0.3, 2.5)})
    )
    assert isinstance(gemini, ChatGoogleGenerativeAI)
    assert gemini.google_api_key.get_secret_value() == "g-key"


def test_gemini_embeddings_use_output_dimensionality() -> None:
    model = "google_genai:gemini-embedding-001"
    settings = make_settings(embedding_model=model, embedding_api_key="g-key",
                             model_prices={model: (0.15, 0)})
    embeddings = build_embeddings(settings)
    assert isinstance(embeddings, GoogleGenerativeAIEmbeddings)
    assert embeddings.output_dimensionality == 256

    off = build_embeddings(settings.model_copy(update={"embedding_request_dimensions": False}))
    assert off.output_dimensionality is None


# --- calls through an OpenAI-compatible server (AC-25, FR-20, FR-22) -------


@pytest.mark.asyncio
async def test_chat_and_embed_hit_base_url_with_own_keys_and_are_recorded(
    db_url: str, fake: FakeOpenAI
) -> None:
    conn = await _connect(db_url)
    try:
        models = Models(make_settings(fake), conn)
        reply = await models.chat("Say hello", project="group/p", agent="test")
        [vector] = await models.embed(["def foo(): pass"], project="group/p")
        events = await _events(conn)
    finally:
        await conn.close()

    assert reply.text == "Hello from fake"
    assert len(vector) == 256
    (chat_path, chat_auth, chat_body), (emb_path, emb_auth, emb_body) = fake.requests
    assert chat_path == "/v1/chat/completions" and chat_auth == "Bearer sk-chat-key"
    assert chat_body["model"] == "gpt-4o-mini"
    assert emb_path == "/v1/embeddings" and emb_auth == "Bearer sk-embed-key"
    assert emb_body["dimensions"] == 256
    assert emb_body["input"] == ["def foo(): pass"]  # text, not token ids

    llm, emb = events
    assert (llm["event_type"], llm["model"], llm["tokens_in"], llm["tokens_out"]) == (
        "llm.call", "openai:gpt-4o-mini", 1000, 500,
    )
    assert float(llm["cost_usd"]) == pytest.approx((1000 * 0.15 + 500 * 0.60) / 1e6)
    assert (llm["project"], llm["agent"], llm["outcome"]) == ("group/p", "test", "ok")
    assert emb["event_type"] == "embedding.call" and emb["tokens_in"] > 0
    assert float(emb["cost_usd"]) > 0


@pytest.mark.asyncio
async def test_no_dimensions_param_and_wrong_size_raises_naming_both(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        with FakeOpenAI(embedding_size=1536) as fake:
            settings = make_settings(fake, embedding_request_dimensions=False)
            with pytest.raises(EmbeddingSizeError, match="1536.*256"):
                await Models(settings, conn).embed(["x"], project="group/p")
        [event] = await _events(conn)
    finally:
        await conn.close()
    [(_, _, body)] = fake.requests
    assert "dimensions" not in body
    assert event["event_type"] == "embedding.call"
    assert "1536" in event["outcome"]


@pytest.mark.asyncio
async def test_budget_blocks_before_any_request(db_url: str, fake: FakeOpenAI) -> None:
    conn = await _connect(db_url)
    try:
        await record_event(conn, project="group/p", type="llm.call", cost_usd=10)
        models = Models(make_settings(fake), conn)
        with pytest.raises(BudgetExceeded):
            await models.chat("hi", project="group/p")
        with pytest.raises(BudgetExceeded):
            await models.embed(["hi"], project="group/p")
    finally:
        await conn.close()
    assert fake.requests == []


@pytest.mark.asyncio
async def test_provider_error_is_recorded_without_the_key(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        # Nothing listens on port 9: the call fails with a connection error.
        settings = make_settings(chat_base_url="http://127.0.0.1:9/v1",
                                 chat_api_key="sk-secret-123456789",
                                 embedding_api_key="sk-embed-key")
        models = Models(settings, conn)
        with pytest.raises(Exception):
            await models.chat("hi", project="group/p")
        [event] = await _events(conn)
    finally:
        await conn.close()
    assert event["event_type"] == "llm.call"
    assert event["outcome"].startswith("error:")
    assert "sk-secret-123456789" not in event["outcome"]
    assert float(event["cost_usd"]) == 0


@pytest.mark.asyncio
async def test_chat_needs_no_embedding_key_because_embeddings_are_built_on_use(
    db_url: str, fake: FakeOpenAI
) -> None:
    """Reviews make chat calls only (DECISION-e2c20be7), so no embedding key at startup."""
    conn = await _connect(db_url)
    try:
        settings = Settings(_env_file=None, **{**REQUIRED_SETTINGS,
                                               "chat_base_url": fake.base_url,
                                               "chat_api_key": "sk-chat-key"})
        models = Models(settings, conn)
        assert models.embeddings is None  # not built by the constructor
        reply = await models.chat("hi", project="group/p")
    finally:
        await conn.close()
    assert reply.text == "Hello from fake"


# --- central masking (FR-9, NFR-4, AC-11) ----------------------------------

AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
PEM = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0B\n-----END PRIVATE KEY-----"
SECRETS = (AWS_KEY, "MIIEvQIBADANBgkqhkiG9w0B")


@pytest.mark.parametrize(
    "messages",
    [
        f"Review this: {AWS_KEY}",
        [("system", "You review code."), ("human", f"diff:\n{PEM}")],
        [SystemMessage("You review code."), HumanMessage(f"key {AWS_KEY}")],
        [{"role": "user", "content": f"key {AWS_KEY}"}],
        [HumanMessage(content=[{"type": "text", "text": f"key {AWS_KEY}"}, f"and {PEM}"])],
        ChatPromptTemplate.from_messages([("human", "{diff}")]).invoke({"diff": PEM}),
    ],
    ids=["str", "tuples", "messages", "dicts", "content-blocks", "prompt-value"],
)
def test_every_chat_input_form_is_masked(messages: object) -> None:
    masked = mask_messages(messages)
    text = repr([m.content for m in masked])
    assert "[MASKED:" in text
    assert not any(secret in text for secret in SECRETS)


def test_mask_messages_keeps_roles_and_ordinary_text() -> None:
    system, human = mask_messages([("system", "Be brief."), ("human", "def foo(): pass")])
    assert (system.type, system.content) == ("system", "Be brief.")
    assert (human.type, human.content) == ("human", "def foo(): pass")


@pytest.mark.asyncio
async def test_provider_receives_only_masked_text(db_url: str, fake: FakeOpenAI) -> None:
    conn = await _connect(db_url)
    try:
        models = Models(make_settings(fake), conn)
        await models.chat(
            [("system", "You review code."), ("human", f"{AWS_KEY}\n{PEM}")], project="group/p"
        )
        await models.embed([f"password = 'x7Kq9mPz2Lw'\n{PEM}"], project="group/p")
        events = await _events(conn)
    finally:
        await conn.close()

    sent = repr([body for _, _, body in fake.requests])
    assert not any(secret in sent for secret in (*SECRETS, "x7Kq9mPz2Lw"))
    assert "[MASKED:aws_access_key]" in sent and "[MASKED:private_key]" in sent
    assert "[MASKED:secret]" in sent
    assert "You review code." in sent
    assert [e["event_type"] for e in events] == ["llm.call", "embedding.call"]
