"""提示词契约：price_text 只写数字部分（货币符号/单位/「原样保留」旧文案已移除）。"""

from __future__ import annotations

import pytest

from menu2db import prompts

_NUMERIC_ONLY_HINTS = ("只写数字", "数字部分", "只填数字", "只保留数字", "仅写数字", "仅填数字")


def _assert_numeric_price_text(prompt: str) -> None:
    # 示例改为纯数字；旧示例「¥38/份」与「原样保留」表述不应再出现。
    assert '"price_text": "38"' in prompt
    assert '"¥38/份"' not in prompt
    assert "原样保留" not in prompt
    assert any(hint in prompt for hint in _NUMERIC_ONLY_HINTS)


@pytest.mark.parametrize(
    "prompt",
    [prompts.SYSTEM_PROMPT, prompts.VLM_SYSTEM_PROMPT],
    ids=["text", "vlm"],
)
def test_prompt_requires_numeric_price_text(prompt):
    _assert_numeric_price_text(prompt)
