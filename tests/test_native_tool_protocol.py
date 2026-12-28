"""原生 Tool Calling 协议：消息保留、content=null、tools 透传。"""

from __future__ import annotations

import json

import pytest

from llm.base import LLMRequestError, normalize_messages
from llm.openai_compatible import (
    HTTPResult,
    OpenAICompatibleProvider,
)


def test_normalize_messages_preserves_assistant_tool_calls_and_tool_result():
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "workspace_read",
                    "arguments": json.dumps({"path": "a.txt"}),
                },
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "workspace_read",
            "content": "hello",
        },
        {"role": "user", "content": "继续"},
    ]

    normalized = normalize_messages(messages)

    assert normalized[0]["role"] == "assistant"
    assert normalized[0]["content"] == ""
    assert normalized[0]["tool_calls"][0]["id"] == "call_1"
    assert normalized[0]["tool_calls"][0]["function"]["name"] == "workspace_read"
    assert normalized[1] == {
        "role": "tool",
        "content": "hello",
        "tool_call_id": "call_1",
        "name": "workspace_read",
    }
    assert normalized[2] == {"role": "user", "content": "继续"}


def test_normalize_messages_requires_tool_call_id_for_tool_role():
    with pytest.raises(LLMRequestError, match="tool_call_id"):
        normalize_messages([{
            "role": "tool",
            "content": "hello",
        }])


def _provider(http_post=None):
    return OpenAICompatibleProvider(
        {
            "base_url": "https://proxy.example.com/v1",
            "api_key_env": "NOT_USED",
        },
        default_model="proxy-model",
        http_post=http_post,
        api_key_override="test-key",
    )


def test_provider_accepts_null_content_with_tool_calls_and_passes_tools():
    seen = {}

    def post(url, payload, headers, timeout):
        seen["payload"] = dict(payload)
        body = {
            "model": "proxy-model",
            "choices": [{
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_9",
                        "type": "function",
                        "function": {
                            "name": "workspace_read",
                            "arguments": json.dumps({"path": "a.txt"}),
                        },
                    }],
                },
            }],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            },
        }
        return HTTPResult(status=200, body=json.dumps(body), headers={})

    provider = _provider(post)
    tools = [{
        "type": "function",
        "function": {
            "name": "workspace_read",
            "description": "read file",
            "parameters": {"type": "object", "properties": {}},
        },
    }]

    response = provider.generate(
        messages="hi",
        model="proxy-model",
        tool_call_format="standard",
        tools=tools,
        tool_choice="auto",
    )

    assert "tools" in seen["payload"]
    assert seen["payload"]["tools"] == tools
    assert seen["payload"]["tool_choice"] == "auto"
    assert response.content == ""
    assert response.tool_calls_source == "api"
    assert response.tool_calls[0]["id"] == "call_9"
    assert response.tool_calls[0]["function"]["name"] == "workspace_read"


def test_provider_roundtrips_tool_messages_in_request():
    seen = {}

    def post(url, payload, headers, timeout):
        seen["payload"] = dict(payload)
        body = {
            "model": "proxy-model",
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "ok"},
            }],
            "usage": {"total_tokens": 3},
        }
        return HTTPResult(status=200, body=json.dumps(body), headers={})

    provider = _provider(post)
    provider.generate(
        messages=[
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "workspace_read", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "call_1", "content": "hi"},
        ],
        model="proxy-model",
    )

    messages = seen["payload"]["messages"]
    assert messages[0]["tool_calls"][0]["id"] == "call_1"
    assert messages[1]["role"] == "tool"
    assert messages[1]["tool_call_id"] == "call_1"
