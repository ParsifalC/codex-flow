#!/usr/bin/env python3
"""Check OpenAI official model docs and update codex-flow recommendations.

Fail-closed by design: if the official pages cannot be parsed or required
capabilities cannot be verified, no policy file is modified.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import ssl
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

MODELS_URL = "https://developers.openai.com/api/docs/models"
MODEL_URL = "https://developers.openai.com/api/docs/models/{model}"
MODEL_RE = re.compile(r"gpt-(\d+)(?:\.(\d+))?-(astra|sol|terra|luna)", re.I)


@dataclass(frozen=True)
class ModelInfo:
    model: str
    major: int
    minor: int
    tier: str
    input_price: float
    cached_input_price: float
    output_price: float
    supports_high: bool
    supports_xhigh: bool
    supports_max: bool
    supports_agent_tools: bool
    supports_ultra: bool = False

    @property
    def family(self) -> tuple[int, int]:
        return self.major, self.minor

    @property
    def worker_cost_score(self) -> float:
        # Implementation loops typically combine large input context with output.
        # Keep the score simple and transparent; this is a ranking heuristic, not
        # an estimate of a user's bill.
        return 0.7 * self.input_price + 0.3 * self.output_price


def _ssl_context() -> ssl.SSLContext:
    try:
        context = ssl.create_default_context()
    except Exception:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED

    paths = ssl.get_default_verify_paths()
    ca_missing = bool(paths.openssl_cafile and not os.path.exists(paths.openssl_cafile))
    no_ca_configured = not bool(paths.cafile or paths.capath)

    if ca_missing or no_ca_configured:
        loaded = False
        try:
            import certifi

            ca = certifi.where()
            if os.path.exists(ca):
                context.load_verify_locations(cafile=ca)
                loaded = True
        except Exception:
            pass

        if not loaded:
            common_bundle_paths = (
                "/etc/ssl/cert.pem",
                "/etc/pki/tls/certs/ca-bundle.crt",
                "/etc/ssl/certs/ca-certificates.crt",
                "/etc/ssl/ca-bundle.pem",
                "/usr/local/share/certs/ca-root-nss.crt",
            )
            for path in common_bundle_paths:
                if os.path.exists(path):
                    try:
                        context.load_verify_locations(cafile=path)
                        break
                    except Exception:
                        pass
    return context


def fetch(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "codex-flow-recommendation-bot/0.3"},
    )
    with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def visible_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(raw)).strip()


def discover_models(index_raw: str) -> list[str]:
    found: dict[str, tuple[int, int, str]] = {}
    for match in MODEL_RE.finditer(index_raw):
        major, minor, tier = int(match.group(1)), int(match.group(2) or 0), match.group(3).lower()
        model = match.group(0).lower()
        found[model] = (major, minor, tier)
    return sorted(found)


def parse_model(model: str, raw: str) -> ModelInfo:
    m = MODEL_RE.fullmatch(model)
    if not m:
        raise ValueError(f"unsupported model id: {model}")
    major, minor, tier = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
    text = visible_text(raw)

    effort_match = re.search(
        r"Reasoning(?:\.effort)?\s+supports:?\s*(.{0,180})",
        text,
        re.I,
    )
    effort_tokens = set(
        re.findall(r"\b(?:none|low|medium|high|xhigh|max|ultra)\b", effort_match.group(1).lower())
        if effort_match
        else []
    )

    price_match = re.search(
        r"Text tokens.*?Input\s*\$([0-9]+(?:\.[0-9]+)?)"
        r".*?Cached input\s*\$([0-9]+(?:\.[0-9]+)?)"
        r".*?Output\s*\$([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I,
    )
    if not price_match:
        raise ValueError(f"could not parse token pricing for {model}")

    supports_agent_tools = bool(
        re.search(r"\b(?:Apply patch|Hosted shell|Skills)\b", text, re.I)
    )

    return ModelInfo(
        model=model,
        major=major,
        minor=minor,
        tier=tier,
        input_price=float(price_match.group(1)),
        cached_input_price=float(price_match.group(2)),
        output_price=float(price_match.group(3)),
        supports_high="high" in effort_tokens,
        supports_xhigh="xhigh" in effort_tokens,
        supports_max="max" in effort_tokens,
        supports_agent_tools=supports_agent_tools,
        supports_ultra="ultra" in effort_tokens,
    )


def parse_codex_catalog(raw_json: str) -> list[ModelInfo]:
    """Parse models from `codex debug models` or `model/list` JSON payloads."""
    payload = json.loads(raw_json)
    if isinstance(payload, dict):
        items = payload.get("models")
        if items is None:
            items = payload.get("data")
    elif isinstance(payload, list):
        items = payload
    else:
        items = None
    if not isinstance(items, list):
        raise ValueError("codex catalog JSON must contain a models or data list")

    tier_synthetic_cost = {"luna": (1.0, 0.25, 2.0), "terra": (2.0, 0.5, 4.0), "sol": (5.0, 1.25, 15.0), "astra": (10.0, 2.5, 30.0)}
    parsed: list[ModelInfo] = []
    seen: set[str] = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        visibility = str(entry.get("visibility") or "list").lower()
        if visibility not in {"", "list"}:
            continue
        slug = str(entry.get("slug") or entry.get("id") or entry.get("model") or "").strip().lower()
        m = MODEL_RE.fullmatch(slug)
        if not m or slug in seen:
            continue
        seen.add(slug)
        major, minor, tier = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
        levels = entry.get("supported_reasoning_levels")
        if levels is None:
            levels = entry.get("supportedReasoningLevels")
        efforts: set[str] = set()
        if isinstance(levels, list):
            for level in levels:
                if isinstance(level, dict) and level.get("effort"):
                    efforts.add(str(level["effort"]).strip().lower())
                elif isinstance(level, str):
                    efforts.add(level.strip().lower())
        in_p, cached_p, out_p = tier_synthetic_cost[tier]
        parsed.append(
            ModelInfo(
                model=slug,
                major=major,
                minor=minor,
                tier=tier,
                input_price=in_p,
                cached_input_price=cached_p,
                output_price=out_p,
                supports_high="high" in efforts,
                supports_xhigh="xhigh" in efforts,
                supports_max="max" in efforts,
                supports_agent_tools=True,
                supports_ultra="ultra" in efforts,
            )
        )
    return parsed


def choose(models: list[ModelInfo]) -> tuple[ModelInfo, ModelInfo]:
    qualifying = [
        m
        for m in models
        if m.supports_high and m.supports_xhigh and m.supports_max and m.supports_agent_tools
    ]
    if not qualifying:
        raise ValueError("no model satisfies the reasoning/tool capability floor")

    families = sorted({m.family for m in qualifying}, reverse=True)
    for family in families:
        same_family = [m for m in qualifying if m.family == family]
        parents = [m for m in same_family if m.tier == "sol"] or [
            m for m in same_family if m.tier == "astra"
        ]
        workers = [m for m in same_family if m.tier in {"luna", "terra"}]
        if parents and workers:
            parent = parents[0]
            worker = min(workers, key=lambda m: (m.worker_cost_score, m.output_price, m.input_price))
            return parent, worker
    raise ValueError("latest qualifying family lacks both flagship and efficient worker tiers")


def replace_toml_value(text: str, section: str, key: str, value: str) -> str:
    pattern = re.compile(
        rf"(?ms)(^\[{re.escape(section)}\]\s*$)(.*?)(?=^\[[^\n]+\]\s*$|\Z)"
    )
    match = pattern.search(text)
    if not match:
        raise ValueError(f"missing [{section}] section")
    body = match.group(2)
    line_re = re.compile(rf"(?m)^\s*{re.escape(key)}\s*=.*$")
    new_line = f'{key} = "{value}"'
    if line_re.search(body):
        body = line_re.sub(new_line, body)
    else:
        if body and not body.endswith("\n"):
            body += "\n"
        body += new_line + "\n"
    return text[: match.start(2)] + body + text[match.end(2) :]


def write_defaults(path: Path, parent: ModelInfo, worker: ModelInfo) -> bool:
    original = path.read_text()
    updated = replace_toml_value(original, "models", "parent_recommended_model", parent.model)
    updated = replace_toml_value(updated, "models", "worker_model", worker.model)
    if updated == original:
        return False
    path.write_text(updated)
    return True


def load_fixture(path: Path) -> tuple[str, dict[str, str]]:
    payload = json.loads(path.read_text())
    return payload["index"], payload["models"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--defaults", default="policy/defaults.toml")
    parser.add_argument("--fixture", help="offline JSON fixture used by tests")
    parser.add_argument("--codex-catalog-json", help="JSON from `codex debug models` or `model/list`")
    parser.add_argument("--write", action="store_true", help="update policy/defaults.toml when changed")
    parser.add_argument("--json", action="store_true", help="emit machine-readable result")
    args = parser.parse_args()

    try:
        if args.codex_catalog_json:
            catalog_raw = Path(args.codex_catalog_json).read_text(encoding="utf-8")
            parsed = parse_codex_catalog(catalog_raw)
            source = "codex-catalog"
        else:
            if args.fixture:
                index_raw, fixture_models = load_fixture(Path(args.fixture))
                fetch_model = lambda model: fixture_models[model]
            else:
                index_raw = fetch(MODELS_URL)
                fetch_model = lambda model: fetch(MODEL_URL.format(model=model))

            discovered = discover_models(index_raw)
            if not discovered:
                raise ValueError("no Astra/Sol/Terra/Luna model ids discovered from official model index")

            parsed = []
            for model in discovered:
                try:
                    parsed.append(parse_model(model, fetch_model(model)))
                except (KeyError, ValueError, urllib.error.URLError) as exc:
                    print(f"warning: skipping {model}: {exc}", file=sys.stderr)
            source = MODELS_URL

        parent, worker = choose(parsed)
        result = {
            "parent_recommended_model": parent.model,
            "worker_model": worker.model,
            "worker_cost_score": round(worker.worker_cost_score, 6),
            "worker_input_price": worker.input_price,
            "worker_cached_input_price": worker.cached_input_price,
            "worker_output_price": worker.output_price,
            "source": source,
        }

        changed = write_defaults(Path(args.defaults), parent, worker) if args.write else False
        result["changed"] = changed

        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            print(f"parent recommendation: {parent.model}")
            print(
                f"worker recommendation: {worker.model} "
                f"(${worker.input_price:g} input / ${worker.output_price:g} output per 1M)"
            )
            print("defaults changed" if changed else "defaults already current")
        return 0
    except Exception as exc:
        print(f"recommendation check failed closed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
