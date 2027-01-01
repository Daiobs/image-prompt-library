"""Opt-in image API provider. Secrets live outside the asset library."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit, urlunsplit

import httpx
from PIL import Image

from backend.config import resolve_openai_compatible_config_path
from backend.services.generation_jobs import (
    GenerationJobConflict, GenerationJobRepository, compatible_input_specs, frozen_reference_matches, guard_image_post,
    resolve_generation_input_image_path,
)
from backend.services.image_store import MAX_IMAGE_PIXELS
from backend.services.image_download import download_image, ImageDownloadError, MAX_IMAGE_BYTES
from backend.services.image_api_stream import PARTIAL_EVENTS, ImageStreamError, iter_image_events, read_json_response
from backend.services.agent_diagnostics import safe_diagnostics, network_configuration_diagnostics
from backend.services.api_network import (
    NETWORK_DEFAULTS, ApiNetworkError, create_api_client, public_network_settings,
    update_network_settings, validate_network_settings,
)
from backend.services.model_catalog import (
    ERRORS as CATALOG_ERRORS, ModelCatalogCache, ModelCatalogError,
    connection_fingerprint, empty_catalog, fetch_models,
)

PROVIDER_ID = "openai_compatible"
logger = logging.getLogger(__name__)
AUTH_MODE = "api_key"
MAX_INPUT_IMAGES = 4
ASPECT_RATIO_SIZES = {
    "auto": "auto", "1:1": "1024x1024", "3:4": "864x1152",
    "9:16": "720x1280", "4:3": "1152x864", "16:9": "1280x720",
}
_config_lock = Lock()
_catalog_refreshes = {}
IMAGE_25_MODELS = tuple(f"gpt-image-2.5-{variant}{snapshot}" for variant in ("flare", "sunburst") for snapshot in ("", "-2026-09-08"))


# Preserve only public moderation enums, never provider prompts, credentials or raw payloads.
MODERATION_CATEGORIES = frozenset({
    "sexual", "sexual/minors", "violence", "violence/graphic", "hate", "hate/threatening",
    "harassment", "harassment/threatening", "self-harm", "self-harm/intent",
    "self-harm/instructions", "illicit", "illicit/violent",
})


def _safe_moderation_details(value):
    if not isinstance(value, dict):
        return None
    stage = value.get("moderation_stage")
    result = {"moderation_stage": stage if isinstance(stage, str) and stage in {"input", "output"} else "unknown"}
    categories = value.get("categories")
    if isinstance(categories, list):
        result["categories"] = sorted({entry for entry in categories if isinstance(entry, str) and entry in MODERATION_CATEGORIES})
    return result


class OpenAICompatibleError(RuntimeError):
    def __init__(self, message, diagnostics=None):
        super().__init__(message)
        self.diagnostics = diagnostics or {"category": "local_validation"}


class ModelCatalogProfileNotFound(OpenAICompatibleError):
    pass


class OpenAICompatibleApiKeyRequired(OpenAICompatibleError):
    pass


class OpenAICompatibleDiscoveryRequired(OpenAICompatibleError):
    pass


def requested_image_size(parameters):
    if parameters.get("aspect_ratio_prompt_injection") is True:
        ratio = parameters.get("requested_aspect_ratio", "auto")
        if ratio not in ASPECT_RATIO_SIZES:
            raise OpenAICompatibleError("Unsupported requested aspect ratio")
        # Ratio-only controls leave pixels to the service; historical explicit sizes remain exact.
        return str(parameters.get("size") or "auto")
    # Explicit pixels (including auto) and frozen historical values always win.
    if parameters.get("size") is not None:
        return str(parameters["size"])
    ratio = parameters.get("requested_aspect_ratio")
    if ratio is None:
        return str(parameters.get("size") or "auto")
    if ratio not in ASPECT_RATIO_SIZES:
        raise OpenAICompatibleError("Unsupported requested aspect ratio")
    return ASPECT_RATIO_SIZES[ratio]


# Keep in sync with compatibleRecipe.ts: 1% relative error allows pixel rounding.
ASPECT_RATIO_RELATIVE_TOLERANCE = 0.01


def image_dimension_mismatches(requested, decoded):
    ratio = requested.get("requested_aspect_ratio")
    match = re.fullmatch(r"([1-9][0-9]*):([1-9][0-9]*)", ratio) if isinstance(ratio, str) else None
    target = int(match[1]) / int(match[2]) if match else None
    size = requested.get("size")
    pixels = re.fullmatch(r"([1-9][0-9]*)x([1-9][0-9]*)", size) if isinstance(size, str) else None
    issues = []
    differs = lambda w, h: abs(w / h / target - 1) > ASPECT_RATIO_RELATIVE_TOLERANCE
    if pixels and target and differs(int(pixels[1]), int(pixels[2])):
        issues.append({"field": "requested_aspect_ratio", "kind": "request_settings_conflict",
                       "requested": ratio, "explicit_size": size})
    width, height = (decoded or {}).get("width"), (decoded or {}).get("height")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        return issues
    if pixels:
        if size != f"{width}x{height}":
            issues.append({"field": "size", "requested": size, "actual": f"{width}x{height}"})
    elif target and differs(width, height):
        issues.append({"field": "requested_aspect_ratio", "kind": "output_mismatch", "requested": ratio,
                       "actual": f"{width}x{height}", "relative_tolerance": ASPECT_RATIO_RELATIVE_TOLERANCE})
    return issues


def normalize_image_parameters(parameters, default_model=""):
    result = dict(parameters or {})
    model = result.get("model") or default_model
    if not isinstance(model, str) or not model.strip():
        raise OpenAICompatibleError("Image model is required")
    result["model"] = model.strip()
    result["size"] = requested_image_size(result)
    result["quality"] = result.get("quality", "low")
    if result["size"] != "auto" and not re.fullmatch(r"([1-9][0-9]*)x([1-9][0-9]*)", result["size"]):
        raise OpenAICompatibleError("Size must be auto or WIDTHxHEIGHT positive integers")
    # Gateways can map arbitrary model aliases; do not infer quality support from names.
    qualities = {"auto", "low", "medium", "high", "xhigh", "max"}
    if result["model"] in IMAGE_25_MODELS:
        if result["size"] != "auto":
            match = re.fullmatch(r"([1-9][0-9]*)x([1-9][0-9]*)", result["size"])
            if not match:
                raise OpenAICompatibleError("Size must be auto or WIDTHxHEIGHT positive integers")
            width, height = map(int, match.groups())
            if max(width, height) > 3840 or width % 16 or height % 16 or max(width, height) > 3 * min(width, height) or not 655360 <= width * height <= 8294400:
                raise OpenAICompatibleError("Image 2.5 size requires multiples of 16, edges <=3840, ratio <=3 and 655360–8294400 pixels")
    if not isinstance(result["quality"], str) or result["quality"] not in qualities:
        raise OpenAICompatibleError("Unsupported quality for the selected image model")
    result["background"] = result.get("background", "auto")
    result["output_format"] = result.get("output_format", "png")
    # Optional on the wire: preserve omitted historical settings and provider defaults.
    if "moderation" in result and result["moderation"] not in ("auto", "low"):
        raise OpenAICompatibleError("Moderation must be auto or low")
    if result["background"] not in ("auto", "opaque", "transparent"):
        raise OpenAICompatibleError("Background must be auto, opaque or transparent")
    if result["output_format"] not in ("png", "jpeg", "webp"):
        raise OpenAICompatibleError("Output format must be png, jpeg or webp")
    if result["background"] == "transparent" and result["output_format"] == "jpeg":
        raise OpenAICompatibleError("Transparent background requires PNG or WebP; JPEG is incompatible")
    if result["output_format"] == "png":
        result.pop("output_compression", None)
    elif "output_compression" in result:
        compression = result["output_compression"]
        if type(compression) is not int or not 0 <= compression <= 100:
            raise OpenAICompatibleError("Output compression must be an integer from 0 to 100")
    return result


def _safe_value(value, secret, depth=0):
    if depth > 6:
        return "[NESTED VALUE OMITTED]"
    if isinstance(value, str):
        value = value.replace(secret, "[REDACTED]") if secret else value
        value = re.sub(r"https?://[^\s\"<>]+", "[URL REDACTED]", value)
        value = re.sub(r"(?i)(?:authorization|cookie)\s*[:=][^\r\n]*", "[REDACTED]", value)
        value = re.sub(r"(?i)(bearer\s+\S+|(?:api[_-]?key|authorization|cookie|(?:client[_-]?)?secret|password|(?:access[_-]?|refresh[_-]?|session[_-]?)?token)[\"']?\s*[:=]\s*[\"']?[^\s,;\"'}]+|sk-[A-Za-z0-9_-]+|eyJ[A-Za-z0-9_.-]+)", "[REDACTED]", value)
        value = re.sub(r"[A-Za-z0-9+/=_-]{128,}", "[LONG VALUE REDACTED]", value)
        return value[:1500]
    if isinstance(value, dict):
        safe = {}
        for key, item in list(value.items())[:40]:
            key = str(key)
            token_count = re.fullmatch(r"(?:input|output|prompt|completion|total|cached|reasoning|image|text|audio|accepted_prediction|rejected_prediction)_tokens", key)
            token_details = re.fullmatch(r"(?:input|output|prompt|completion)_tokens_details", key)
            allowed_usage = (token_count and type(item) in (int, float)) or (token_details and isinstance(item, dict))
            if re.search(r"(?i)authorization|cookie|token|secret|password|api.?key|b64|url", key) and not allowed_usage:
                continue
            safe[_safe_value(key, secret, depth + 1)[:100]] = _safe_value(item, secret, depth + 1)
        return safe
    if isinstance(value, list):
        return [_safe_value(item, secret, depth + 1) for item in value[:40]]
    return value if value is None or isinstance(value, (bool, int, float)) else None


def normalize_base_url(value: str, mode: str = "versioned") -> str:
    if mode not in ("versioned", "custom"):
        raise OpenAICompatibleError("Unsupported API URL mode")
    parts = urlsplit(str(value).strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise OpenAICompatibleError("Base URL must be an HTTP(S) address without credentials, query, or fragment")
    path = parts.path.rstrip("/")
    if "/images/" in path:
        raise OpenAICompatibleError("Base URL must not contain an image endpoint")
    if mode == "versioned":
        while path.endswith("/v1"):
            path = path[:-3]
        path += "/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


class OpenAICompatibleConfig:
    def __init__(self, path=None, library_path=None):
        self.path = Path(path).expanduser() if path else resolve_openai_compatible_config_path()
        self.library_path = library_path
        if library_path is not None:
            self.validate_path(library_path)

    def validate_path(self, library_path):
        if self.path.resolve().is_relative_to(Path(library_path).expanduser().resolve()):
            raise OpenAICompatibleError("Provider credentials must be outside the asset library")

    @staticmethod
    def _defaults():
        return {"display_name": "Third-party API", "base_url": "", "api_key": "", "model": "", "timeout": 300,
                "models": [], "base_url_mode": "versioned", "stream": False, "partial_images": 0,
                "response_format": "auto", "protocol": "openai_compatible", "service_preset": "generic", "service_preset_mode": "auto", **NETWORK_DEFAULTS}

    @staticmethod
    def _validate_options(value):
        from backend.services.providers.profiles import protocol
        selected_protocol = protocol(value)
        from backend.services.providers.muse import service_preset
        preset = service_preset(value)
        value.update(validate_network_settings(value))
        if not isinstance(value["models"], list) or len(value["models"]) > 100 or any(
            not isinstance(model, str) or not model.strip() or len(model.strip()) > 200 or
            any(ord(char) < 32 for char in model) for model in value["models"]
        ):
            raise OpenAICompatibleError("Models must be a list of up to 100 non-empty model IDs")
        value["models"] = list(dict.fromkeys(model.strip() for model in value["models"]))
        if value["base_url_mode"] not in ("versioned", "custom"):
            raise OpenAICompatibleError("Unsupported API URL mode")
        if type(value["stream"]) is not bool:
            raise OpenAICompatibleError("Streaming must be true or false")
        if type(value["partial_images"]) is not int or not 0 <= value["partial_images"] <= 3:
            raise OpenAICompatibleError("Partial image count must be an integer from 0 to 3")
        formats = ('auto', 'url', 'b64_json') if selected_protocol == 'seedream_native' else ('auto',) if selected_protocol == 'gemini_native' else ('auto', 'b64_json')
        if value["response_format"] not in formats:
            raise OpenAICompatibleError("Response format is not supported by the selected protocol")
        if selected_protocol != 'openai_compatible' and (value['stream'] or value['partial_images']):
            raise OpenAICompatibleError('Native image streaming is not yet enabled; disable stream and partial previews')
        if preset == 'muse' and (value['stream'] or value['partial_images']):
            raise OpenAICompatibleError('Muse Images does not support streaming or partial previews')

    def _document(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {"profiles": {}, "default_profile_id": None}
            if not isinstance(raw, dict):
                raise ValueError()
            if "profiles" not in raw:
                raw = {"profiles": {"legacy": raw}, "default_profile_id": "legacy"}
            if not isinstance(raw["profiles"], dict):
                raise ValueError()
            profiles = {}
            for profile_id, source in raw["profiles"].items():
                self._validate_id(profile_id)
                if not isinstance(source, dict):
                    raise ValueError()
                value = self._defaults()
                value.update({key: source[key] for key in value if key in source})
                if any(not isinstance(value[key], str) for key in ("display_name", "base_url", "api_key", "model")):
                    raise ValueError()
                if type(value["timeout"]) is not int or not 1 <= value["timeout"] <= 1800:
                    raise ValueError()
                self._validate_options(value)
                profiles[profile_id] = value
            default_id = raw.get("default_profile_id")
            if default_id is not None and default_id not in profiles:
                raise ValueError()
            return {"profiles": profiles, "default_profile_id": default_id}
        except Exception:
            raise OpenAICompatibleError("Provider configuration could not be read") from None

    @staticmethod
    def _validate_id(profile_id):
        if not isinstance(profile_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", profile_id):
            raise OpenAICompatibleError("Invalid provider profile ID")

    def read(self, profile_id=None):
        document = self._document()
        selected = profile_id if profile_id is not None else document["default_profile_id"]
        if selected is None and profile_id is None:
            return {**self._defaults(), "id": "legacy"}
        self._validate_id(selected)
        if selected not in document["profiles"]:
            raise OpenAICompatibleError("Selected third-party API profile no longer exists; choose a profile before generating")
        return {**document["profiles"][selected], "id": selected}

    def _public(self, value):
        from backend.services.providers.native_params import protocol_capabilities
        from backend.services.providers.muse import service_preset, capabilities
        catalog = self._cached_model_catalog(value)
        value = dict(value)
        present = bool(value.pop("api_key", ""))
        network = public_network_settings(value)
        value.pop("proxy_url", None)
        return {**value, "api_key_present": present, "configured": bool(value["base_url"] and present),
                "model_catalog": catalog, "image_capabilities": capabilities() if service_preset(value) == 'muse' else protocol_capabilities(value.get("protocol", "openai_compatible")), **network}

    def _cached_model_catalog(self, settings):
        if not settings["base_url"] or not settings["api_key"]:
            return empty_catalog()
        try:
            from backend.services.providers.profiles import normalize_profile_url, protocol
            root = normalize_profile_url(settings["base_url"], settings["base_url_mode"], protocol(settings))
        except OpenAICompatibleError:
            return empty_catalog()
        catalog = ModelCatalogCache(self.path).read(
            settings["id"], connection_fingerprint(settings, root), settings["api_key"])
        from backend.services.providers.muse import service_preset, annotate_models
        return {**catalog, 'models': annotate_models(catalog['models'])} if service_preset(settings) == 'muse' else catalog

    def _catalog_profile(self, profile_id):
        self._validate_id(profile_id)
        document = self._document()
        if profile_id not in document["profiles"]:
            raise ModelCatalogProfileNotFound("Selected third-party API profile no longer exists")
        return {**document["profiles"][profile_id], "id": profile_id}

    def model_catalog(self, profile_id):
        """A local read only, including when called by provider/status endpoints."""
        return self._cached_model_catalog(self._catalog_profile(profile_id))

    def refresh_model_catalog(self, profile_id, http_client=None):
        """Fetch saved credentials only; stale in-flight responses never change the cache."""
        with _config_lock:
            settings = self._catalog_profile(profile_id)
            if not settings["base_url"] or not settings["api_key"]:
                return {**empty_catalog(), "error": CATALOG_ERRORS["not_configured"]}
            from backend.services.providers.profiles import normalize_profile_url, protocol
            root = normalize_profile_url(settings["base_url"], settings["base_url_mode"], protocol(settings))
            fingerprint = connection_fingerprint(settings, root)
            initial_stat = self.path.stat()
            revision = (initial_stat.st_mtime_ns, initial_stat.st_size, initial_stat.st_ino)
            refresh_key = (str(self.path.resolve()), profile_id)
            token = object()
            _catalog_refreshes[refresh_key] = token
        try:
            models, error = None, None
            try:
                from backend.services.providers.registry import catalog_for_profile
                models = catalog_for_profile(settings).discover_models(
                    root, settings["api_key"], http_client, network_settings=settings)
            except ModelCatalogError as exc:
                error = CATALOG_ERRORS[exc.code]
            checked_at = datetime.now(timezone.utc).isoformat()
            with _config_lock:
                current = self._catalog_profile(profile_id)
                current_stat = self.path.stat()
                current_root = normalize_profile_url(current["base_url"], current["base_url_mode"], protocol(current))
                if (revision != (current_stat.st_mtime_ns, current_stat.st_size, current_stat.st_ino)
                        or fingerprint != connection_fingerprint(current, current_root)):
                    return {**self._cached_model_catalog(current), "error": CATALOG_ERRORS["changed"]}
                if _catalog_refreshes.get(refresh_key) is not token:
                    return {**self._cached_model_catalog(current), "error": CATALOG_ERRORS["superseded"]}
                cache = ModelCatalogCache(self.path)
                catalog = cache.read(profile_id, fingerprint, settings["api_key"])
                catalog.update(checked_at=checked_at, error=error)
                if models is not None:
                    catalog.update(models=models, fetched_at=checked_at)
                if self.library_path is None:
                    raise OpenAICompatibleError("Active library path is required to save model cache")
                try:
                    cache.write(profile_id, fingerprint, catalog, self._document()["profiles"], self.library_path)
                except (OSError, ValueError, TypeError):
                    raise OpenAICompatibleError("Could not save model catalog") from None
                return self._cached_model_catalog(current)
        finally:
            with _config_lock:
                if _catalog_refreshes.get(refresh_key) is token:
                    del _catalog_refreshes[refresh_key]

    def public(self, profile_id=None):
        return self._public(self.read(profile_id))

    def public_profiles(self):
        document = self._document()
        return {"profiles": [self._public({**value, "id": key}) for key, value in document["profiles"].items()],
                "default_profile_id": document["default_profile_id"]}

    def _write(self, document, library_path=None):
        library = library_path if library_path is not None else self.library_path
        if library is None:
            raise OpenAICompatibleError("Active library path is required to save credentials")
        self.validate_path(library)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="compatible-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(document, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            Path(name).chmod(0o600)
            os.replace(name, self.path)
        except Exception:
            Path(name).unlink(missing_ok=True)
            raise OpenAICompatibleError("Provider configuration could not be saved") from None

    def save(self, payload, library_path=None, profile_id=None):
        if not isinstance(payload, dict):
            raise OpenAICompatibleError("Configuration must be an object")
        with _config_lock:
            document = self._document()
            profile_id = profile_id or document["default_profile_id"] or "legacy"
            self._validate_id(profile_id)
            value = dict(document["profiles"].get(profile_id, self._defaults()))
            value.update(update_network_settings(value, payload))
            for field in ("display_name", "base_url", "model"):
                if field in payload:
                    value[field] = str(payload[field] or "").strip()
            for field in ("models", "base_url_mode", "stream", "partial_images", "response_format", "protocol", "service_preset", "service_preset_mode"):
                if field in payload:
                    value[field] = payload[field]
            self._validate_options(value)
            from backend.services.providers.profiles import normalize_profile_url, protocol
            value["base_url"] = normalize_profile_url(value["base_url"], value["base_url_mode"], protocol(value))
            if not value["display_name"]:
                raise OpenAICompatibleError("Display name is required")
            try:
                value["timeout"] = int(payload.get("timeout", value["timeout"]))
                if not 1 <= value["timeout"] <= 1800:
                    raise ValueError()
            except (ValueError, TypeError):
                raise OpenAICompatibleError("Timeout must be between 1 and 1800 seconds") from None
            if payload.get("remove_api_key"):
                value["api_key"] = ""
            elif str(payload.get("api_key") or "").strip():
                value["api_key"] = str(payload["api_key"]).strip()
            elif value.get("api_key") and profile_id in document["profiles"]:
                # A saved key belongs to the address it was entered for. Never
                # send it to a new endpoint unless the user enters it again.
                previous = document["profiles"][profile_id]
                try:
                    previous_url = normalize_profile_url(previous.get("base_url", ""), previous.get("base_url_mode", "versioned"), protocol(previous))
                except OpenAICompatibleError:
                    previous_url = ""
                if previous_url != value["base_url"] or protocol(previous) != protocol(value):
                    raise OpenAICompatibleApiKeyRequired("Enter the API key again when changing the Base URL or protocol")
            previous = document['profiles'].get(profile_id)
            if (previous and previous.get('service_preset') == 'muse'
                    and previous.get('service_preset_mode', 'auto') == 'auto'
                    and value.get('service_preset') == 'muse'
                    and value.get('service_preset_mode', 'auto') == 'auto'):
                from backend.services.providers.muse import discovery_target_identity, has_recent_muse_detection
                if discovery_target_identity(previous) != discovery_target_identity(value):
                    if 'service_preset' in payload or 'service_preset_mode' in payload:
                        if not has_recent_muse_detection(value, self.path):
                            raise OpenAICompatibleDiscoveryRequired(
                                'Run model discovery again for the changed connection, or choose the Muse adapter manually.')
                    else:
                        # Legacy partial saves cannot carry fresh adapter intent.
                        value['service_preset'] = 'generic'
            document["profiles"][profile_id] = value
            if document["default_profile_id"] is None or payload.get("make_default") is True:
                document["default_profile_id"] = profile_id
            self._write(document, library_path)
        return self.public(profile_id)

    def delete(self, profile_id):
        with _config_lock:
            document = self._document()
            if profile_id not in document["profiles"]:
                raise OpenAICompatibleError("Selected third-party API profile no longer exists")
            del document["profiles"][profile_id]
            if document["default_profile_id"] == profile_id:
                document["default_profile_id"] = next(iter(document["profiles"]), None)
            self._write(document)
        return self.public_profiles()

    def copy_profile(self, profile_id, new_id, display_name=None):
        """Copy credentials on the server; never round-trip a key through the UI."""
        self._validate_id(profile_id)
        self._validate_id(new_id)
        with _config_lock:
            document = self._document()
            if profile_id not in document["profiles"] or new_id in document["profiles"]:
                raise OpenAICompatibleError("Source profile is missing or destination already exists")
            source = document["profiles"][profile_id]
            name = display_name if display_name is not None else source["display_name"][:94] + " Copy"
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
                raise OpenAICompatibleError("Display name must contain 1 to 100 characters")
            copied = {**source, "display_name": name.strip()}
            # Insert immediately after its source while preserving every other ID.
            ordered = {}
            for key, value in document["profiles"].items():
                ordered[key] = value
                if key == profile_id:
                    ordered[new_id] = copied
            document["profiles"] = ordered
            self._write(document)
            return self.public_profiles()

    def reorder_profiles(self, profile_ids):
        with _config_lock:
            document = self._document()
            if not isinstance(profile_ids, list):
                raise OpenAICompatibleError("Profile order must be a complete list")
            for profile_id in profile_ids:
                self._validate_id(profile_id)
            if len(profile_ids) != len(set(profile_ids)) or set(profile_ids) != set(document["profiles"]):
                raise OpenAICompatibleError("Profile order must include every existing profile exactly once")
            document["profiles"] = {key: document["profiles"][key] for key in profile_ids}
            self._write(document)
            return self.public_profiles()

    def set_default(self, profile_id):
        with _config_lock:
            document = self._document()
            if profile_id not in document["profiles"]:
                raise OpenAICompatibleError("Selected third-party API profile no longer exists")
            document["default_profile_id"] = profile_id
            self._write(document)
        return self.public_profiles()

    def status(self):
        broken = False
        try:
            value = self.public()
            if value["base_url"]:
                from backend.services.providers.profiles import normalize_profile_url, protocol
                normalize_profile_url(value["base_url"], value["base_url_mode"], protocol(value))
        except OpenAICompatibleError:
            broken = True
            value = {"display_name": "OpenAI compatible images", "api_key_present": False, "base_url": "", "model": ""}
        ready = bool(value["api_key_present"] and value["base_url"])
        return {"provider": PROVIDER_ID, "display_name": value["display_name"], "auth_mode": AUTH_MODE,
                "optional": True, "configured": bool(value["base_url"]), "authenticated": value["api_key_present"],
                "available": ready, "state": "connected" if ready else "not_connected", "reason": None if ready else "not_configured",
                "status": "auth_error" if broken else ("ready" if ready else "login_required"), "message": "Provider configuration could not be read" if broken else ("Locally configured; live connectivity and image generation are not verified" if ready else "Configure image API settings first"),
                "verification": {"configuration_complete": ready, "connectivity_verified": False, "image_generation_verified": False},
                "can_generate": ready, "features": {"text_to_image": ready, "text_reference_to_image": ready, "image_edit": ready, "title_suggestion": False},
                "max_input_images": MAX_INPUT_IMAGES, "image_models": list(dict.fromkeys(([value["model"]] if value["model"] else []) + value.get("models", []) + (list(IMAGE_25_MODELS) if value.get("protocol", "openai_compatible") == "openai_compatible" else value.get("image_capabilities", {}).get("known_models", [])))),
                "default_image_model": value["model"], "model": value["model"], "api_key_present": value["api_key_present"],
                **(self.public_profiles() if not broken else {"profiles": [], "default_profile_id": None})}


def _inspect_image(data, details=False):
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError()
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
            if image.format not in {"PNG", "JPEG", "WEBP"}:
                raise ValueError()
            if details:
                has_alpha = "A" in image.getbands() or "transparency" in image.info
                return {"format": image.format, "width": image.width, "height": image.height,
                        "has_alpha": has_alpha, "has_transparent_pixels": has_alpha and image.convert("RGBA").getchannel("A").getextrema()[0] < 255}
            return image.format, image.width, image.height
    except Exception:
        raise OpenAICompatibleError("Image data could not be decoded safely") from None


class OpenAICompatibleProvider:
    def __init__(self, config=None, http_client=None, download_client=None):
        self.download_client = download_client
        self.config = config or OpenAICompatibleConfig()
        self.http_client = http_client

    def _input_images(self, job, library_path):
        # Only errors from this local preparation phase can establish that
        # missing pixels prevented dispatch. Never recategorize a provider error.
        try:
            return self._read_inputs(job, library_path)
        except OpenAICompatibleError as exc:
            if exc.diagnostics.get("category") == "reference_missing":
                raise
            raise OpenAICompatibleError(str(exc), {"category": "reference_missing"}) from None
        except (GenerationJobConflict, OSError, ValueError, Image.DecompressionBombError):
            raise OpenAICompatibleError("Reference image is missing or invalid; no request was sent",
                                        {"category": "reference_missing"}) from None

    def _read_inputs(self, job, library_path):
        raw_images = compatible_input_specs(job)
        if not isinstance(raw_images, list) or len(raw_images) > MAX_INPUT_IMAGES:
            raise OpenAICompatibleError("Invalid reference image list")
        images = []
        repo = GenerationJobRepository(library_path)
        for raw in raw_images:
            if not isinstance(raw, dict):
                raise OpenAICompatibleError("Invalid reference image")
            if raw.get("source") == "library" and raw.get("image_id"):
                if raw.get("result_path"):
                    path, mime = resolve_generation_input_image_path(library_path, raw["result_path"], allowed_roots={"generation-references"})
                    data = path.read_bytes()
                else:
                    try:
                        _, data, mime = repo.read_library_reference(raw["image_id"])
                    except (GenerationJobConflict, OSError):
                        raise OpenAICompatibleError("Library reference is missing or changed; no request was sent",
                                                    {"category": "reference_missing"}) from None
            elif raw.get("data_url"):
                header, _, encoded = raw["data_url"].partition(",")
                if not header.startswith("data:image/") or ";base64" not in header:
                    raise OpenAICompatibleError("Invalid reference image data")
                data = base64.b64decode(encoded, validate=True)
            elif raw.get("result_path"):
                path, mime = resolve_generation_input_image_path(library_path, raw["result_path"])
                data = path.read_bytes()
            else:
                raise OpenAICompatibleError("Missing reference image")
            if not frozen_reference_matches(job, raw, data, library_path=library_path):
                label = "library reference" if raw.get("source") == "library" else "reference image"
                raise OpenAICompatibleError(f"The frozen {label} changed; no request was sent",
                                            {"category": "reference_missing"})
            fmt, _, _ = _inspect_image(data)
            ext = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[fmt]
            images.append((f"reference-{len(images) + 1}.{ext}", data, Image.MIME[fmt]))
        return images

    def generate(self, prompt, parameters, input_images=None, on_partial=None, *, edit_mask=None):
        settings = self.config.read(parameters.get("compatible_profile_id"))
        from backend.services.providers.muse import service_preset, normalize_parameters, image_payload
        preset = service_preset(settings)
        if "local_edit" in parameters or edit_mask is not None:
            if (preset != 'generic' or len(input_images or []) != 1 or not edit_mask
                    or "local_edit" not in parameters):
                raise OpenAICompatibleError("局部编辑需要一张已核验的原图和遮罩。")
        if parameters.get('service_preset', 'generic') != preset:
            raise OpenAICompatibleError('The saved service preset changed; create a new explicit request')
        if settings.get('protocol', 'openai_compatible') != 'openai_compatible' or parameters.get('protocol', 'openai_compatible') != 'openai_compatible':
            raise OpenAICompatibleError('The saved API protocol changed; create a new explicit request')
        from backend.services.providers.profiles import queued_target_identity
        if '_queued_target' in parameters and parameters['_queued_target'] != queued_target_identity(settings):
            raise OpenAICompatibleError('The saved connection changed; create a new explicit request', {
                'category': 'local_validation', 'configuration_reason': 'queued_target_changed',
                'error': {'code': 'network_configuration'}})
        parameters = {k: v for k, v in parameters.items() if k != '_queued_target'}
        if not settings["api_key"]:
            raise OpenAICompatibleError("Image API key is missing")
        from backend.services.providers.params import CanonicalImageRequest, OpenAIImageParamMapper
        if preset == 'muse':
            from backend.services.providers.params import MappedImageRequest
            normalized = normalize_parameters(parameters, settings['model'])
            transport = {key: normalized.get(key, settings[key]) for key in ('base_url_mode', 'stream', 'partial_images', 'response_format')}
            OpenAICompatibleConfig._validate_options({**settings, **transport})
            if not isinstance(prompt, str) or not prompt.strip():
                raise OpenAICompatibleError('Generation prompt is required')
            mapped = MappedImageRequest(normalized, transport, image_payload(prompt, normalized, transport, input_images or []), prompt)
        else:
            mapped = OpenAIImageParamMapper().to_wire(CanonicalImageRequest(prompt, parameters), settings)
        normalized, transport, payload = mapped.normalized, mapped.transport, mapped.payload
        request_prompt = mapped.effective_prompt
        inputs = input_images or []
        endpoint = "/images/edits" if inputs else "/images/generations"
        url = normalize_base_url(settings["base_url"], transport["base_url_mode"]) + endpoint
        started_at = datetime.now(timezone.utc).isoformat()
        started = time.monotonic()
        diagnostics = {"endpoint": url, "started_at": started_at}
        http_started = None

        def fail(category, message, error=None):
            diagnostics.update(category=category, elapsed_seconds=round(time.monotonic() - started, 3))
            if http_started is not None:
                diagnostics.setdefault('provider_ms', round((time.monotonic() - http_started) * 1000, 3))
            if isinstance(error, dict):
                diagnostics["error"] = safe_diagnostics({'error': error},
                    secrets=(settings['api_key'], prompt, request_prompt), allow_message=category != 'local_validation')['error']
            # Never concatenate upstream prose/JSON into a persisted or visible error.
            raise OpenAICompatibleError(message + "; no automatic retry was attempted.", dict(diagnostics)) from None

        client = self.http_client
        try:
            client = client or create_api_client(settings, timeout=settings["timeout"])
            kwargs = {"data": {k: (str(v).lower() if type(v) is bool else str(v)) for k, v in payload.items()}, "files": [("image" if preset == 'muse' else "image[]", item) for item in inputs]} if inputs else {"json": payload}
            if edit_mask is not None:
                kwargs["files"].append(("mask", ("mask.png", edit_mask, "image/png")))
            accept = "text/event-stream, application/json" if transport["stream"] else "application/json"
            guard_image_post(client)
            http_started = time.monotonic()
            with client.stream("POST", url, headers={"Authorization": "Bearer " + settings["api_key"], "Accept": accept},
                               timeout=settings["timeout"], follow_redirects=False, **kwargs) as response:
                diagnostics.update(http_status=response.status_code, content_type=_safe_value(response.headers.get("content-type"), settings["api_key"]),
                                   request_id=_safe_value(response.headers.get("x-request-id") or response.headers.get("request-id"), settings["api_key"]),
                                   retry_after=_safe_value(response.headers.get("retry-after"), settings["api_key"]))
                if response.status_code == 200 and "text/event-stream" in response.headers.get("content-type", "").lower():
                    body = self._stream_body(response, on_partial, transport["partial_images"] if transport["stream"] else 0, fail)
                    diagnostics["response_transport"] = "sse"
                else:
                    # Some compatible gateways ignore stream=true and return normal JSON.
                    # Accept that single response; never send a fallback request.
                    body = read_json_response(response)
                    diagnostics["response_transport"] = "json"
                diagnostics['provider_ms'] = round((time.monotonic() - http_started) * 1000, 3)
        except (OpenAICompatibleError, GenerationJobConflict):
            raise
        except ApiNetworkError as error:
            diagnostics.update(network_configuration_diagnostics(error.message))
            fail("local_validation", str(error), {'code': 'network_configuration'})
        except ImageStreamError as error:
            fail(error.category, str(error))
        except httpx.ConnectTimeout:
            fail("connect_timeout", "Connection timed out; check service logs before resubmitting, upstream billing is unknown")
        except httpx.TimeoutException:
            fail("read_timeout", "Request timed out; upstream may still be generating and charging, check service logs before resubmitting")
        except Exception:
            fail("connection_error", "Image API connection failed; check service logs before resubmitting")
        finally:
            if http_started is not None:
                diagnostics.setdefault('provider_ms', round((time.monotonic() - http_started) * 1000, 3))
            if self.http_client is None and client is not None:
                client.close()
        if not isinstance(body, dict):
            fail("invalid_json_response", "Image API JSON must be an object")
        error_body = body.get("error")
        if not diagnostics["request_id"]:
            request_id = body.get("request_id") or (error_body.get("request_id") if isinstance(error_body, dict) else None)
            if isinstance(request_id, str):
                diagnostics["request_id"] = _safe_value(request_id, settings["api_key"])
        if response.status_code != 200 or body.get("error"):
            category = {401: "authentication", 403: "permission_or_group", 404: "route_or_model", 429: "rate_limit"}.get(response.status_code, "upstream_error" if response.status_code >= 500 else "api_error")
            fail(category, f"Image API returned HTTP {response.status_code}; inspect API credentials, group permissions, model routing or limits as appropriate", body.get("error"))
        if not isinstance(body.get("data"), list) or len(body["data"]) != 1 or not isinstance(body["data"][0], dict):
            fail("missing_image", "Image API must return exactly one image")
        first = body["data"][0]
        encoded = first.get("b64_json")
        image_url = first.get("url")
        diagnostics["image_response"] = {
            "base64_present": isinstance(encoded, str) and bool(encoded),
            "url_present": isinstance(image_url, str) and bool(image_url),
        }
        if isinstance(encoded, str) and encoded:
            diagnostics["image_response"]["transport"] = "base64"
            if len(encoded) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
                fail("image_too_large", "Image Base64 exceeds the 32 MiB limit")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                fail("base64_decode", "Image API returned invalid Base64")
        elif isinstance(image_url, str) and image_url:
            diagnostics["image_response"]["transport"] = "url"
            try:
                data = download_image(image_url, settings["timeout"], self.download_client, network_settings=settings)
            except ImageDownloadError as error:
                fail(error.category, str(error))
        else:
            fail("missing_image", "Image API returned neither a non-empty b64_json nor an image URL")
        try:
            decoded = _inspect_image(data, details=True)
        except OpenAICompatibleError:
            fail("image_decode", "Image API result did not decode to a supported safe image")
        fmt, width, height = decoded["format"], decoded["width"], decoded["height"]
        fields = ("model", "size", "generation_id", "quality", "background", "output_format", "output_compression", "moderation", "usage", "revised_prompt", "request_id", "created")
        top = {key: _safe_value(body[key], settings["api_key"]) for key in fields if key in body}
        item = {key: _safe_value(first[key], settings["api_key"]) for key in fields if key in first}
        actual = {key: item[key] if key in item else top.get(key) for key in fields}
        for key in ("model", "size", "quality", "background", "output_format", "moderation", "generation_id"):
            if actual[key] is not None and not isinstance(actual[key], str):
                actual[key] = None
        actual["request_id"] = actual.get("request_id") or diagnostics["request_id"]
        actual.update(top_level=top, data_item=item, model_label_kind="service_returned_label")
        requested = dict(payload)
        requested.update(transport)
        requested["compatible_profile_id"] = settings["id"]
        requested["compatible_profile_name"] = parameters.get("compatible_profile_name") or settings["display_name"]
        if preset == 'muse':
            requested['service_preset'] = preset
        if "requested_aspect_ratio" in parameters:
            requested["requested_aspect_ratio"] = parameters["requested_aspect_ratio"]
        if normalized.get("aspect_ratio_prompt_injection") is True:
            requested["aspect_ratio_prompt_injection"] = True
        mismatches = image_dimension_mismatches(requested, decoded)
        if "output_format" in payload and payload["output_format"] != fmt.lower():
            mismatches.append({"field": "output_format", "requested": payload["output_format"], "actual": fmt.lower()})
        if payload.get("background") == "transparent" and not decoded["has_transparent_pixels"]:
            mismatches.append({"field": "background", "requested": "transparent", "actual": "no_transparent_pixels"})
        if "quality" in payload and payload["quality"] != "auto" and actual.get("quality") and payload["quality"] != actual["quality"]:
            mismatches.append({"field": "quality", "requested": payload["quality"], "actual": actual["quality"]})
        metadata = {"provider": PROVIDER_ID, "auth_mode": AUTH_MODE, "requested": requested, "response": actual,
                    "model": actual.get("model"), "image_model": actual.get("model"), "decoded_image": decoded, "mismatches": mismatches,
                    "request_diagnostics": {**diagnostics, "elapsed_seconds": round(time.monotonic() - started, 3)},
                    "mode": "image_edit" if inputs else "text_to_image", "input_image_count": len(inputs)}
        if normalized.get("aspect_ratio_prompt_injection") is True:
            metadata["original_prompt"] = prompt
        extension = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[fmt]
        return data, "openai-compatible." + extension, metadata

    @staticmethod
    def _stream_body(response, on_partial, partial_count, fail):
        seen = set()
        preview_error = None
        for event, value in iter_image_events(response):
            if value.get("error") or event == "error":
                return {"error": value.get("error") or value, "request_id": value.get("request_id")}
            if event in PARTIAL_EVENTS:
                index = value.get("partial_image_index")
                if type(index) is not int or not 0 <= index < 3:
                    preview_error = ("invalid_stream", "Image API partial image index is invalid")
                    continue
                if index in seen or index >= partial_count:
                    continue
                encoded = value.get("b64_json")
                if not isinstance(encoded, str) or not encoded or len(encoded) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
                    preview_error = ("invalid_stream", "Image API partial image data is missing or exceeds the size limit")
                    continue
                try:
                    data = base64.b64decode(encoded, validate=True)
                    decoded = _inspect_image(data, details=True)
                except (ValueError, TypeError, OpenAICompatibleError):
                    preview_error = ("image_decode", "Image API partial image did not decode to a supported safe image")
                    continue
                seen.add(index)
                if on_partial is not None:
                    try:
                        on_partial(data, {"width": decoded["width"], "height": decoded["height"],
                                          "partial_image_index": index, "output_format": decoded["format"].lower()})
                    except Exception:
                        # A preview is display-only. Losing it must not abandon a
                        # paid request whose final image may still arrive.
                        logger.warning("Could not store partial image preview; continuing the stream", exc_info=True)
            elif event in ("image_generation.completed", "image_edit.completed"):
                if not isinstance(value.get("b64_json"), str) or not value["b64_json"]:
                    fail("missing_image", "Image API completion did not contain a final image")
                # Reuse exactly the same final-image validation and metadata path as JSON.
                return {**{key: item for key, item in value.items() if key != "b64_json"}, "data": [value]}
        # A preview cannot decide the outcome of a paid POST. Only report its
        # diagnostic at EOF when no final result or explicit error superseded it.
        if preview_error:
            fail(*preview_error)
        fail("incomplete_stream", "Image API stream ended without a completed image; upstream outcome and billing are unknown, check service logs before resubmitting")

    def run_job(self, library_path, job_id):
        from backend.services.providers.job_runner import run_image_job
        return run_image_job(self, library_path, job_id,
                             provider_id=PROVIDER_ID, error_type=OpenAICompatibleError,
                             repository_factory=GenerationJobRepository)
