"""Channel line-up of the whole TV: order, blocked and dead channels.

The administrator's order and blocked channels (/etc/dede-tv/lineup.json,
root-owned) apply to the internet channels (the provider's M3U) and the
own channels alike:

    {"order": ["iptv:trt1.tr", "own:Dede Film", ...], "blocked": ["iptv:x"]}

Without that file every channel keeps the number its playlist gives it.
With it, the visible channels are numbered 1, 2, 3 ... in that order;
channels it does not name yet follow; blocked ones are left out.

The guard notes channels whose stream is gone in dead.json; they stay in the
list, grey and skipped. channels.json lists every channel (no addresses) for
the administration console."""
import json
import os
import re
import tempfile
from pathlib import Path

LINEUP = Path(os.environ.get("DEDE_LINEUP", "/etc/dede-tv/lineup.json"))
SHARED = Path(os.environ.get("DEDE_LINEUP_DIR", "/srv/dede-tv/lineup"))
SUMMARY = SHARED / "channels.json"
DEAD = SHARED / "dead.json"
MAX_FILE = 4 * 1024 * 1024
MAX_CHANNELS = 2000
ATTRIBUTE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')


def split_extinf(extinf):
    """(attribute part, channel name): the name follows the first comma
    outside quotes."""
    quoted = False
    for index, char in enumerate(extinf):
        if char == '"':
            quoted = not quoted
        elif char == "," and not quoted:
            return extinf[:index], extinf[index + 1:].strip()
    return extinf, ""


def parse_m3u(text, kind="iptv"):
    """(header lines, entries). An entry is a dict with key, name, number
    (tvg-chno or None), the #EXTINF line, further # lines and the URL."""
    header, entries, current, seen = [], [], None, {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            current = {"extinf": line, "extra": []}
        elif line.startswith("#"):
            if current is None:
                header.append(line)
            else:
                current["extra"].append(line)
        elif current is not None:
            head, name = split_extinf(current["extinf"])
            attributes = dict(ATTRIBUTE.findall(head))
            name = name or attributes.get("tvg-name", "")
            ident = attributes.get("tvg-id", "").strip() if kind == "iptv" else ""
            key = f"{kind}:{ident or name}"
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > 1:
                key = f"{key}#{seen[key]}"
            try:
                number = int(attributes.get("tvg-chno", ""))
            except ValueError:
                number = None
            current.update(key=key, name=name, number=number, url=line, kind=kind)
            entries.append(current)
            current = None
            if len(entries) >= MAX_CHANNELS:
                break
    return header, entries


def with_number(extinf, number):
    if re.search(r'tvg-chno="[^"]*"', extinf):
        return re.sub(r'tvg-chno="[^"]*"', f'tvg-chno="{number}"', extinf, count=1)
    return re.sub(r"^(#EXTINF:\s*-?[0-9.]+)", rf'\1 tvg-chno="{number}"', extinf, count=1)


def render_m3u(header, entries):
    lines = header[:] if header and header[0].startswith("#EXTM3U") else ["#EXTM3U", *header]
    for entry in entries:
        lines.append(with_number(entry["extinf"], entry["number"])
                     if entry["number"] is not None else entry["extinf"])
        lines.extend(entry["extra"])
        lines.append(entry["url"])
    return "\n".join(lines) + "\n"


def read_json(path, default):
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            return default
        value = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def read_lineup(path=LINEUP):
    """None without a line-up, else {"order": [...], "blocked": set()}."""
    if not os.path.exists(path):
        return None
    value = read_json(path, {})
    order = [k for k in value.get("order", []) if isinstance(k, str)][:MAX_CHANNELS]
    blocked = {k for k in value.get("blocked", []) if isinstance(k, str)}
    return {"order": order, "blocked": blocked}


def assign(iptv, own, lineup):
    """Sets each entry's number (None = blocked) and returns all entries,
    visible ones by number. Without a line-up the playlists' numbers stay."""
    entries = iptv + sorted(own, key=lambda e: (e["number"] is None, e["number"] or 0))
    if lineup is None:
        return sorted(entries, key=lambda e: (e["number"] is None, e["number"] or 0))
    by_key = {e["key"]: e for e in entries}
    ordered = [by_key[k] for k in dict.fromkeys(lineup["order"]) if k in by_key]
    named = {e["key"] for e in ordered}
    ordered += [e for e in sorted(entries, key=lambda e: (e["number"] is None, e["number"] or 0))
                if e["key"] not in named]
    number = 0
    for entry in ordered:
        if entry["key"] in lineup["blocked"]:
            entry["number"] = None
        else:
            number += 1
            entry["number"] = number
    return ordered


def write_atomic(path, text, mode=0o644):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            os.fchmod(output.fileno(), mode)
            output.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def summary(entries):
    return json.dumps({"channels": [{"key": e["key"], "name": e["name"], "kind": e["kind"],
                                     "number": e["number"]} for e in entries]},
                      ensure_ascii=False, indent=1) + "\n"


def read_dead(path=DEAD):
    """{key: since (unix time)} of the channels noted as dead."""
    value = read_json(path, {})
    return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, int)}


def write_dead(dead, path=DEAD):
    write_atomic(path, json.dumps(dead, ensure_ascii=False, sort_keys=True) + "\n")
