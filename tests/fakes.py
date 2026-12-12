"""Offline test doubles: no network, no LLM, no GitLab (NFR-8)."""

from __future__ import annotations

from typing import Any, Iterable

from langchain_core.messages import AIMessage


class FakeLLM:
    """Stand-in for a LangChain chat model that replays canned replies.

    Records every input in ``calls`` so tests can assert what was sent.
    """

    def __init__(self, responses: Iterable[str] = ("fake response",)) -> None:
        self.responses = list(responses) or ["fake response"]
        self.calls: list[Any] = []

    def invoke(self, messages: Any, **kwargs: Any) -> AIMessage:
        self.calls.append(messages)
        index = min(len(self.calls) - 1, len(self.responses) - 1)
        return AIMessage(content=self.responses[index])

    async def ainvoke(self, messages: Any, **kwargs: Any) -> AIMessage:
        return self.invoke(messages, **kwargs)


class FakeGitLab:
    """In-memory GitLab REST client returning canned responses per path.

    Records ``(method, path, kwargs)`` in ``calls``. Pass ``error`` to make
    every call fail, for retry and publish-failure tests.
    """

    def __init__(
        self,
        responses: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.responses = dict(responses or {})
        self.error = error
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        self.calls.append((method, path, kwargs))
        if self.error is not None:
            raise self.error
        return self.responses.get(path, {})

    def get(self, path: str, **kwargs: Any) -> Any:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> Any:
        return self.request("POST", path, **kwargs)
