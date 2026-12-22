"""Дополнительные тесты ai/model_clients/registry.py (_extra)."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

import ai.model_clients as model_clients_pkg
from ai.model_clients.registry import (
    ModelRegistry,
    _abbr_variants,
    _groq_models,
    _sambanova_models,
    provider_module,
    short_model_title,
    short_model_titles,
)

registry_module = importlib.import_module("ai.model_clients.registry")


def _handler(module: str, name: str = "handler"):
    def handler():
        return None

    handler.__module__ = module
    handler.__name__ = name
    return handler


class ProviderModuleTests(SimpleTestCase):
    def test_provider_module_variants(self):
        self.assertEqual(
            provider_module(_handler("ai.model_clients.ollama")), "ollama",
        )
        self.assertEqual(provider_module(_handler("ollama")), "ollama")
        self.assertEqual(provider_module(_handler("")), "")
        self.assertEqual(provider_module(None), "")
        self.assertEqual(provider_module(SimpleNamespace()), "")
        self.assertEqual(provider_module(_handler(None)), "")


class ProviderTablesTests(SimpleTestCase):
    def test_groq_models_table(self):
        models = _groq_models()
        self.assertEqual(len(models), 5)
        self.assertIn("Groq_Llama_3_3_70B", models)
        self.assertEqual(
            models["Groq_Gpt_Oss_20B"]["handler"].__module__,
            "ai.model_clients.groq",
        )
        reg = ModelRegistry(models)
        self.assertEqual(reg.billing("Groq_Llama_3_3_70B"), "free")

    def test_sambanova_models_table(self):
        models = _sambanova_models()
        self.assertEqual(len(models), 10)
        self.assertIn("DeepSeek_R1_Distill_Llama_70B", models)
        reg = ModelRegistry(models)
        self.assertTrue(reg.capabilities("DeepSeek_R1_Distill_Llama_70B")["reasoning"])
        self.assertEqual(reg.billing("DeepSeek_V3_1"), "paid")


class ModelRegistryUnitTests(SimpleTestCase):
    def test_init_copies_input_dict(self):
        source = {"A": {"title": "Alpha"}}
        reg = ModelRegistry(source)
        source["B"] = {"title": "Beta"}
        self.assertIsNotNone(reg.get("A"))
        self.assertIsNone(reg.get("B"))
        self.assertEqual(list(reg.keys()), ["A"])
        self.assertEqual(list(reg.items()), [("A", {"title": "Alpha"})])

    def test_get_handler_title_and_title_to_key_fallbacks(self):
        reg = ModelRegistry({
            "with_title": {"title": "Title", "handler": _handler("x")},
            "no_title": {"handler": _handler("x")},
            "empty_title": {"title": "", "handler": _handler("x")},
            "no_handler": {"title": "No handler"},
        })
        self.assertEqual(reg.title("with_title"), "Title")
        self.assertEqual(reg.title("no_title"), "no_title")
        self.assertEqual(reg.title("empty_title"), "empty_title")
        self.assertEqual(reg.title("missing"), "missing")
        self.assertEqual(reg.title_to_key(), {
            "Title": "with_title",
            "no_title": "no_title",
            "empty_title": "empty_title",
            "No handler": "no_handler",
        })
        self.assertIsNotNone(reg.handler("with_title"))
        self.assertIsNone(reg.handler("no_handler"))
        self.assertIsNone(reg.handler("missing"))
        self.assertEqual(reg.get("missing"), None)

    def test_capabilities_defaults_and_coercion(self):
        reg = ModelRegistry({
            "full": {"capabilities": {"text": True, "vision": True, "reasoning": False}},
            "partial": {"capabilities": {"vision": True}},
            "truthy": {"capabilities": {"text": 0, "vision": 1, "reasoning": "yes"}},
            "non_dict": {"capabilities": "vision"},
            "none": {"capabilities": None},
            "no_caps": {},
        })
        self.assertEqual(reg.capabilities("full"), {
            "text": True, "vision": True, "reasoning": False,
        })
        self.assertEqual(reg.capabilities("partial"), {
            "text": True, "vision": True, "reasoning": False,
        })
        self.assertEqual(reg.capabilities("truthy"), {
            "text": False, "vision": True, "reasoning": True,
        })
        default = {"text": True, "vision": False, "reasoning": False}
        for key in ("non_dict", "none", "no_caps", "unknown"):
            with self.subTest(key=key):
                caps = reg.capabilities(key)
                self.assertEqual(caps, default)
                self.assertIsNot(caps, registry_module._DEFAULT_CAPABILITIES)
                caps["vision"] = True
                self.assertFalse(reg.capabilities(key)["vision"])

    def test_implemented_overrides_and_defaults(self):
        reg = ModelRegistry({
            "base": {
                "capabilities": {"text": True, "vision": False, "reasoning": True},
            },
            "reason_off": {
                "capabilities": {"text": True, "vision": False, "reasoning": True},
                "implemented": {"reasoning": False},
            },
            "partial_override": {
                "capabilities": {"text": True, "vision": True, "reasoning": False},
                "implemented": {"vision": False, "reasoning": True},
            },
            "with_unknown_key": {
                "capabilities": {"text": False, "vision": False, "reasoning": False},
                "implemented": {"text": True, "audio": True},
            },
            "non_dict_override": {
                "capabilities": {"vision": True},
                "implemented": ["reasoning"],
            },
            "non_dict_caps": {
                "capabilities": "bad",
                "implemented": {"reasoning": True},
            },
        })
        self.assertEqual(reg.implemented("base"), {
            "text": True, "vision": False, "reasoning": True,
        })
        self.assertEqual(reg.implemented("reason_off"), {
            "text": True, "vision": False, "reasoning": False,
        })
        self.assertEqual(reg.implemented("partial_override"), {
            "text": True, "vision": False, "reasoning": True,
        })
        self.assertEqual(reg.implemented("with_unknown_key"), {
            "text": True, "vision": False, "reasoning": False,
        })
        self.assertEqual(reg.implemented("non_dict_override"), {
            "text": True, "vision": True, "reasoning": False,
        })
        self.assertEqual(reg.implemented("non_dict_caps"), {
            "text": True, "vision": False, "reasoning": True,
        })
        self.assertEqual(reg.implemented("unknown"), {
            "text": True, "vision": False, "reasoning": False,
        })

    def test_billing_by_handler_module(self):
        provider_expectations = {
            "web_deepseek": "free",
            "web_kimi": "free",
            "openrouter": "free",
            "groq": "free",
            "ollama": "paid",
            "sambanova": "paid",
        }
        models = {}
        for provider in provider_expectations:
            models[provider] = {
                "title": provider,
                "handler": _handler(f"ai.model_clients.{provider}"),
            }
        reg = ModelRegistry(models)
        for provider, expected in provider_expectations.items():
            with self.subTest(provider=provider):
                self.assertEqual(reg.billing(provider), expected)
        self.assertEqual(reg.billing("missing"), "")

    def test_billing_fallback_by_key_prefix_and_precedence(self):
        reg = ModelRegistry({
            "Ollama_PaidByPrefix": {"handler": _handler("ai.model_clients.custom")},
            "Web_FreeByPrefix": {"handler": _handler("ai.model_clients.custom")},
            "OR_FreeByPrefix": {"handler": _handler("ai.model_clients.custom")},
            "Groq_FreeByPrefix": {"handler": _handler("ai.model_clients.custom")},
            "UnknownPrefix": {"handler": _handler("ai.model_clients.custom")},
            "Ollama_NoHandler": {"handler": None},
            "Web_NoHandler": {"handler": None},
            "OR_EmptyModule": {"handler": _handler("")},
            "Unknown_NoHandler": {"handler": None},
            "Ollama_ModuleWins": {
                "handler": _handler("ai.model_clients.openrouter"),
            },
            "ollama_lowercase": {"handler": _handler("ai.model_clients.custom")},
            "NoHandlerEntry": {},
        })
        self.assertEqual(reg.billing("Ollama_PaidByPrefix"), "paid")
        self.assertEqual(reg.billing("Web_FreeByPrefix"), "free")
        self.assertEqual(reg.billing("OR_FreeByPrefix"), "free")
        self.assertEqual(reg.billing("Groq_FreeByPrefix"), "free")
        self.assertEqual(reg.billing("UnknownPrefix"), "")
        self.assertEqual(reg.billing("Ollama_NoHandler"), "paid")
        self.assertEqual(reg.billing("Web_NoHandler"), "free")
        self.assertEqual(reg.billing("OR_EmptyModule"), "free")
        self.assertEqual(reg.billing("Unknown_NoHandler"), "")
        # Модуль обработчика имеет приоритет над префиксом ключа.
        self.assertEqual(reg.billing("Ollama_ModuleWins"), "free")
        # Префиксы регистрозависимы.
        self.assertEqual(reg.billing("ollama_lowercase"), "")
        self.assertEqual(reg.billing("NoHandlerEntry"), "")

    def test_register_defaults_and_overwrite(self):
        reg = ModelRegistry({})
        handler = _handler("ai.model_clients.ollama")
        reg.register("M1", "Model 1", handler)
        self.assertEqual(reg.get("M1")["title"], "Model 1")
        self.assertIs(reg.handler("M1"), handler)
        self.assertEqual(reg.capabilities("M1"), {
            "text": True, "vision": False, "reasoning": False,
        })
        self.assertEqual(reg.billing("M1"), "paid")

        reg.register("M2", "Model 2", handler, {"vision": True})
        self.assertEqual(reg.capabilities("M2"), {
            "text": True, "vision": True, "reasoning": False,
        })

        # Пустой dict и None → дефолтные capabilities.
        reg.register("M3", "Model 3", handler, {})
        reg.register("M4", "Model 4", handler, None)
        for key in ("M3", "M4"):
            self.assertEqual(reg.capabilities(key), {
                "text": True, "vision": False, "reasoning": False,
            })

        # Повторная регистрация перезаписывает запись.
        reg.register("M1", "Model 1 New", handler, {"reasoning": True})
        self.assertEqual(reg.title("M1"), "Model 1 New")
        self.assertEqual(reg.capabilities("M1"), {
            "text": True, "vision": False, "reasoning": True,
        })


class ShortModelTitleTests(SimpleTestCase):
    def test_short_model_title_empty_and_override(self):
        self.assertEqual(short_model_title(""), "")
        self.assertEqual(short_model_title(None), "")
        self.assertEqual(short_model_title("   "), "")
        self.assertEqual(short_model_title("Ollama GLM 5.3 Flash"), "OG5.3F")
        self.assertEqual(short_model_title("Ollama GPT-OSS 120B"), "GPTO120")

    def test_short_model_title_tokens_and_numeric_only(self):
        self.assertEqual(short_model_title("Ollama Qwen 3 32B"), "OQ332B")
        self.assertEqual(short_model_title("123 456"), "123456")
        self.assertEqual(short_model_title("3.5 Pro"), "3.5P")
        # Нет ASCII-токенов → первые 6 символов исходной строки.
        self.assertEqual(short_model_title("Модель"), "Модель")
        self.assertEqual(short_model_title("###"), "###")

    def test_short_model_title_variants_empty_via_patch(self):
        with patch("ai.model_clients.registry._abbr_variants", return_value=[]):
            self.assertEqual(short_model_title("Anything"), "")

    def test_abbr_variants_levels(self):
        self.assertEqual(_abbr_variants(""), [""])
        self.assertEqual(_abbr_variants("Ollama GLM 5.2"), ["OG5.2"])
        self.assertEqual(_abbr_variants("Ollama Qwen 5.2")[0], "OQ5.2")
        self.assertIn("OQW5.2", _abbr_variants("Ollama Qwen 5.2"))
        self.assertEqual(_abbr_variants("###"), ["###"])
        self.assertEqual(_abbr_variants("123 456"), ["123456"])
        # Провайдер распознаётся только один раз (повторный токен — буквы).
        self.assertEqual(_abbr_variants("Ollama Ollama 5")[0], "OO5")
        self.assertEqual(_abbr_variants("Super Ollama 5")[0], "SO5")
        self.assertEqual(_abbr_variants("Unknown 5")[0], "U5")

    def test_short_model_titles_empty_blank_dedup_and_order(self):
        self.assertEqual(short_model_titles([]), {})
        self.assertEqual(short_model_titles([None, "", "   "]), {})
        mapping = short_model_titles([
            "Ollama GLM 5.2",
            "Ollama GLM 5.2",
            "Web DeepSeek",
            None,
            "  Web DeepSeek  ",
        ])
        self.assertEqual(mapping, {
            "Ollama GLM 5.2": "OG5.2",
            "Web DeepSeek": "WD",
        })
        self.assertEqual(list(mapping), ["Ollama GLM 5.2", "Web DeepSeek"])

    def test_short_model_titles_collision_uses_next_variant(self):
        with patch.dict(
            registry_module.SHORT_MODEL_TITLE_OVERRIDES,
            {"Ollama GLM 5.2": "OG5.2"},
            clear=True,
        ):
            mapping = short_model_titles([
                "Ollama GLM 5.2",
                "Ollama Gemma 5.2",
            ])
        self.assertEqual(mapping["Ollama GLM 5.2"], "OG5.2")
        self.assertEqual(mapping["Ollama Gemma 5.2"], "OGE5.2")

    def test_short_model_titles_numeric_suffix_after_exhausted_override(self):
        with patch.dict(
            registry_module.SHORT_MODEL_TITLE_OVERRIDES,
            {"Alpha": "X", "Beta": "X", "Gamma": "X"},
            clear=True,
        ):
            mapping = short_model_titles(["Alpha", "Beta", "Gamma"])
        self.assertEqual(mapping, {"Alpha": "X", "Beta": "X2", "Gamma": "X3"})

    def test_short_model_titles_suffix_skips_used_number(self):
        with patch.dict(
            registry_module.SHORT_MODEL_TITLE_OVERRIDES,
            {"Alpha": "X", "Gamma": "X2", "Delta": "X"},
            clear=True,
        ):
            mapping = short_model_titles(["Alpha", "Gamma", "Delta"])
        self.assertEqual(mapping, {
            "Alpha": "X", "Gamma": "X2", "Delta": "X3",
        })
