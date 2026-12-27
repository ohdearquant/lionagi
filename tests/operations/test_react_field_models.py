"""How ReAct builds the response fields of its intermediate options."""

from __future__ import annotations

import asyncio
from typing import ClassVar

from lionagi.protocols.generic.event import Event, EventStatus


class TestHandleFieldModels:
    def test_no_intermediate_returns_empty(self):
        from lionagi.operations.ReAct.ReAct import handle_field_models

        result = handle_field_models(None, None)
        assert result == []

    def test_with_field_models_only(self):
        from lionagi.ln.types import Spec
        from lionagi.operations.ReAct.ReAct import handle_field_models

        fm = Spec(str, name="test_field")
        result = handle_field_models([fm], None)
        assert len(result) == 1
        assert result[0] is fm

    def test_intermediate_options_single_model(self):
        from pydantic import BaseModel

        from lionagi.operations.ReAct.ReAct import handle_field_models

        class MyOutput(BaseModel):
            value: str = ""

        fms = handle_field_models(None, MyOutput)
        assert len(fms) == 1
        assert fms[0].name == "intermediate_response_options"

    def test_intermediate_options_list_of_models(self):
        from pydantic import BaseModel

        from lionagi.operations.ReAct.ReAct import handle_field_models

        class ModelA(BaseModel):
            a: str = ""

        class ModelB(BaseModel):
            b: int = 0

        fms = handle_field_models(None, [ModelA, ModelB])
        assert len(fms) == 1
        assert fms[0].name == "intermediate_response_options"

    def test_intermediate_options_listable(self):
        from pydantic import BaseModel

        from lionagi.operations.ReAct.ReAct import handle_field_models

        class MyOut(BaseModel):
            v: str = ""

        fms = handle_field_models(None, MyOut, intermediate_listable=True)
        assert len(fms) == 1

    def test_intermediate_options_nullable(self):
        from pydantic import BaseModel

        from lionagi.operations.ReAct.ReAct import handle_field_models

        class MyOut(BaseModel):
            v: str = ""

        fms = handle_field_models(None, MyOut, intermediate_nullable=True)
        assert len(fms) == 1

    def test_intermediate_options_with_existing_field_models(self):
        from pydantic import BaseModel

        from lionagi.ln.types import Spec
        from lionagi.operations.ReAct.ReAct import handle_field_models

        class Extra(BaseModel):
            x: int = 0

        fm = Spec(str, name="existing")
        fms = handle_field_models([fm], Extra)
        assert len(fms) == 2
