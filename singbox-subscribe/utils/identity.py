"""Канонический ключ сервера для дедупликации, тегов и хранения в БД."""

import base64
import json
import re
import urllib.parse

PROTOCOL_PREFIXES = (
    "vmess://", "vless://", "trojan://", "ss://", "ssr://",
    "tuic://", "hysteria://", "hysteria2://", "hy2://",
    "socks5://", "socks4://", "wireguard://", "ssh://",
    "snell://", "brook://", "juicity://",
)


def normalize_proxy_key(raw: str) -> str:
    """Возвращает стабильный ключ для сравнения прокси без учёта имени/тэга."""
    value = raw.strip()
    if not value:
        return ""

    lower = value.lower()
    if lower.startswith("vmess://"):
        try:
            # Фрагмент с отображаемым именем не входит в base64.
            encoded = value[8:].split("#", 1)[0]
            rem = len(encoded) % 4
            if rem:
                encoded += "=" * (4 - rem)
            payload = base64.b64decode(encoded, validate=False)
            obj = json.loads(payload.decode("utf-8", errors="ignore") or "{}")
            if isinstance(obj, dict):
                cleaned = {k: v for k, v in obj.items() if k not in {"ps", "name", "remark", "label", "fp"}}
                return "vmess:" + json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        except (ValueError, RecursionError):
            # Некорректное тело сохраняет прежний ключ без фрагмента.
            return value.split("#", 1)[0].lower()
        return value.split("#", 1)[0].lower()

    if lower.startswith(PROTOCOL_PREFIXES):
        try:
            parsed = urllib.parse.urlsplit(value)
            query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            filtered = []
            for key, val in query:
                if key.lower() in {"remarks", "remark", "name", "label", "tag", "n", "fp"}:
                    continue
                filtered.append((key, val))
            cleaned_query = urllib.parse.urlencode(filtered)
            normalized = urllib.parse.urlunsplit(parsed._replace(query=cleaned_query, fragment=""))
            return normalized.lower()
        except ValueError:
            # У некорректного URI отбрасываем метки без разбора адреса.
            without_fragment = value.split("#", 1)[0]
            return re.sub(r"(?i)([?&;](?:remarks|remark|name|label|tag|n|fp)=)[^&;#]*", "", without_fragment).lower()

    return value.lower()
