import pytest

from baton.common import valid_model


@pytest.mark.parametrize("model", ["grok-4.7\nextra", "", None, 7, ["m"], "has space"])
def test_a_malformed_model_becomes_unknown(model):
    assert valid_model(model) == "unknown"


def test_a_well_formed_model_is_kept():
    assert valid_model("claude-opus-5-5") == "claude-opus-5-5"
