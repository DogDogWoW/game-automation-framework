"""Static XUI definitions from configured layout assets."""

from __future__ import annotations

import codecs
import json
import math
import re
from collections.abc import Callable
from copy import deepcopy
from functools import cache
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any
from xml.parsers import expat
from zipfile import ZipFile

Resolver = Callable[[str, str], str | None]
PARSER_VERSION = "1.0"
_CONTRACTS = Path(__file__).resolve().parent.parent / "contracts"
_XML_ENCODING = re.compile(r"""^<\?xml\s+[^?]*?\bencoding\s*=\s*(['"])([^'"]+)\1""")
_START_NAME = re.compile(rb"<[^\s/>]+")
_ATTRIBUTE = re.compile(rb"""\s+([^\s=/>]+)\s*=\s*(["'])(.*?)\2""", re.DOTALL)
_PREFIX = re.compile(r"([A-Za-z][A-Za-z0-9_]*):")
_INTEGER = re.compile(r"[+-]?[0-9]+")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_TEXT_REF = re.compile(r"<([0-9]+::[^<>:\s]+)>")
_RESOURCE_IDS = {"20": re.compile(r"[A-Za-z0-9_]+"), "99": re.compile(r"[0-9]+")}
_UNVERIFIED_TEXT_FIELDS = {("CNTab", "ButtonName"), ("CNCheckBox", "ButtonName")}
_DIMENSIONS = {"VECTOR": {2}, "VECTOR2F": {2}, "INTVECTOR": {1, 2, 4, 5}, "COLOR": {3}}
_BOM_ENCODINGS = (
    (codecs.BOM_UTF32_LE, "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"),
)
_SIGNATURE_ENCODINGS = ((b"<\x00", "utf-16-le"), (b"\x00<", "utf-16-be"))


@cache
def _registries() -> tuple[dict[str, str], set[str], dict[tuple[str, str], str], set[str]]:
    controls, values, semantics = (
        json.loads((_CONTRACTS / f"xui-{name}.json").read_text(encoding="utf-8"))
        for name in ("control-types", "value-types", "attribute-semantics")
    )
    return (
        {"value_parser_version": PARSER_VERSION, "value_registry_version": values["registry_version"],
         "control_registry_version": controls["registry_version"],
         "semantic_registry_version": semantics["registry_version"]},
        {entry["prefix"] for entry in values["known_forms"] if entry["prefix"] is not None},
        {(entry["tag"], entry["attribute"]): entry["semantic"] for entry in semantics["rules"]},
        {entry["tag"] for entry in controls["indexed_control_tags"]},
    )


def _layout_path(path: str) -> str:
    parts = path.replace("\\", "/").split("/")
    if (any(part in {"", ".", ".."} or ":" in part or "\x00" in part for part in parts)
            or not parts[-1].lower().endswith(".xui")):
        raise ValueError(f"Expected a relative XUI path: {path!r}")
    return "/".join(parts)


def _decode(raw: bytes, source: dict, diagnostics: list[dict]) -> str:
    for mark, encoding in _BOM_ENCODINGS:
        if raw.startswith(mark):
            payload, basis = raw[len(mark):], "bom"
            break
    else:
        payload = raw
        encoding = next((codec for mark, codec in _SIGNATURE_ENCODINGS if raw.startswith(mark)), None)
        if encoding:
            basis = "utf16_signature"
        else:
            declaration = _XML_ENCODING.match(raw.decode("latin-1"))
            encoding, basis = (declaration[2], "xml_declaration") if declaration else ("utf-8", "xml_default")

    source.update(encoding=encoding, encoding_basis=basis)
    text = payload.decode(encoding, errors="strict")
    declaration = _XML_ENCODING.match(text)
    if declaration:
        declared = declaration[2]
        source["declared_encoding"] = declared
        if basis in {"bom", "utf16_signature"}:
            declared_codec = codecs.lookup(declared).name
            if declared_codec != encoding and not encoding.startswith(declared_codec + "-"):
                diagnostics.append({"code": "xml_encoding_mismatch", "declared": declared, "actual": encoding})
    # These client assets carry one C-style UTF-16 terminator after the XML.
    if encoding.startswith("utf-16-") and text.endswith("\x00"):
        text = text[:-1]
        source["terminal_nul_bytes_removed"] = 2
    return text


def _number(value: str, *, integer: bool = False) -> int | float:
    if _INTEGER.fullmatch(value):
        result = int(value)
        if not -(1 << 63) <= result < (1 << 63):
            raise ValueError("integer overflow")
        return result
    if integer or not _NUMBER.fullmatch(value):
        raise ValueError("invalid number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("floating-point overflow")
    return result


def _typed_value(prefix: str | None, value: str) -> tuple[str, Any]:
    if prefix is None or prefix == "STR":
        return "string", value
    if prefix == "NUM":
        result = _number(value)
        return ("integer" if isinstance(result, int) else "number"), result
    if prefix == "BOOL":
        if value not in {"true", "false", "True"}:
            raise ValueError("unknown boolean spelling")
        return "boolean", value in {"true", "True"}
    parts = value.split(",")
    if len(parts) not in _DIMENSIONS[prefix]:
        raise ValueError(f"unsupported {prefix} dimension: {len(parts)}")
    components = [_number(part.strip(), integer=prefix == "INTVECTOR") for part in parts]
    if prefix == "VECTOR2F":
        components = [float(component) for component in components]
    return prefix.lower(), components


def _resource_ref(semantic: str | None, value: str) -> tuple[str, str] | None:
    if semantic == "xui_template_path":
        return "xui_template", _layout_path(value)
    if semantic in {"text_resource_candidate", "text_or_resource_candidate", "unverified_text_resource"}:
        match = _TEXT_REF.fullmatch(value)
        if match:
            return "text", match[1]
        if value.startswith("<") and "::" in value:
            raise ValueError("invalid text resource reference")
    return None


def _attribute(name: str, raw: str, decoded: str, semantic: str | None, prefixes: set[str]) -> dict:
    field = {"name": name, "raw": raw, "decoded": decoded, "value": None,
             "value_type": "string", "parse_status": "known", "source": "literal"}
    if semantic:
        field["semantic"] = semantic
    match = _PREFIX.match(decoded)
    prefix = match[1] if match else None
    if prefix is not None and prefix not in prefixes:
        field.update(value_type="unknown", parse_status="unsupported", diagnostic="unknown_prefix")
        return field
    try:
        literal = decoded[match.end():] if match else decoded
        field["value_type"], value = _typed_value(prefix, literal)
        reference = _resource_ref(semantic, value) if prefix == "STR" else None
        if reference:
            category, key = reference
            field.update(resource_category=category, source_ref=key, source="resource",
                         parse_status="unresolved", diagnostic="resource_not_resolved")
        else:
            field["value"] = value
    except ValueError as exc:
        field.update(parse_status="error", diagnostic="invalid_value", detail=str(exc))
    return field


def _expanded_name(name: str) -> tuple[str, str | None]:
    parts = name.split("\x1f")
    if len(parts) == 1:
        return name, None
    uri, local, *prefix = parts
    return f"{prefix[0]}:{local}" if prefix else local, uri


def _parse_xml(text: str, origin: bytes, prefixes: set[str], semantics: dict, controls: set[str]) -> list[dict]:
    data = text.encode("utf-8")
    parser = expat.ParserCreate("UTF-8", "\x1f")
    parser.namespace_prefixes = True
    parser.ordered_attributes = True
    elements: list[dict] = []
    document: list[dict] = []
    positions: list[str] = []
    declared_namespaces: dict[str, tuple[str, str | None]] = {}
    in_cdata = False

    def parent_children() -> list[dict]:
        return elements[-1]["children"] if elements else document

    def start(expanded: str, pairs: list[str]) -> None:
        children = parent_children()
        positions.append(str(len(children)))
        ref = "d-" + sha256(origin + "/".join(positions).encode("ascii")).hexdigest()
        name, uri = _expanded_name(expanded)
        node = {"type": "element", "name": name, "attributes": [], "children": [], "definition_ref": ref}
        if uri:
            node["namespace_uri"] = uri
        if not uri and name in controls:
            node["indexed_control"] = True
        decoded_values = {}
        for attr, value in zip(pairs[::2], pairs[1::2]):
            qname, attr_uri = _expanded_name(attr)
            decoded_values[qname] = (value, attr_uri)
        decoded_values.update(declared_namespaces)
        declared_namespaces.clear()

        # Expat reports the start token offset. Walk that token in source order
        # to retain literal whitespace and entity spellings in each value.
        start_token = _START_NAME.match(data, parser.CurrentByteIndex)
        assert start_token is not None
        offset = start_token.end()
        while lexical := _ATTRIBUTE.match(data, offset):
            attr = lexical[1].decode("utf-8")
            decoded, attr_uri = decoded_values[attr]
            raw = lexical[3].decode("utf-8")
            semantic = None
            if uri is None and attr_uri is None:
                semantic = semantics.get((name, attr))
                if semantic is None and (name, attr) in _UNVERIFIED_TEXT_FIELDS:
                    semantic = "unverified_text_resource"
            if attr == "xmlns" or attr.startswith("xmlns:"):
                field = {"name": attr, "raw": raw, "decoded": decoded, "value": decoded,
                         "value_type": "string", "parse_status": "known", "source": "literal"}
            else:
                field = _attribute(attr, raw, decoded, semantic, prefixes)
            if attr_uri:
                field["namespace_uri"] = attr_uri
            node["attributes"].append(field)
            offset = lexical.end()
        children.append(node)
        elements.append(node)

    def end(_name: str) -> None:
        elements.pop()
        positions.pop()

    def content(kind: str, text_value: str, **extra: str) -> None:
        parent_children().append({"type": kind, "text": text_value, "attributes": [], "children": [], **extra})

    def characters(value: str) -> None:
        siblings = parent_children()
        if in_cdata or (siblings and siblings[-1]["type"] == "text"):
            siblings[-1]["text"] += value
        else:
            content("text", value)

    def cdata(active: bool) -> None:
        nonlocal in_cdata
        in_cdata = active
        if active:
            content("cdata", "")

    def namespace(prefix: str | None, uri: str | None) -> None:
        name = f"xmlns:{prefix}" if prefix else "xmlns"
        declared_namespaces[name] = (uri if uri is not None else "", "http://www.w3.org/2000/xmlns/")

    def doctype(*_args: object) -> None:
        raise ValueError("XUI does not support a document type declaration")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartNamespaceDeclHandler = namespace
    parser.CharacterDataHandler = characters
    parser.StartCdataSectionHandler = lambda: cdata(True)
    parser.EndCdataSectionHandler = lambda: cdata(False)
    parser.CommentHandler = lambda value: content("comment", value)
    parser.ProcessingInstructionHandler = lambda target, value: content("processing_instruction", value, target=target)
    parser.DefaultHandler = lambda value: characters(value) if not elements and value.isspace() else None
    parser.StartDoctypeDeclHandler = doctype
    parser.Parse(data, True)
    return document


def _resolve_attributes(definition: dict, resolve: Resolver | None) -> None:
    if definition["root"] is None:
        return
    diagnostics = definition["diagnostics"]
    pending = [definition["root"]]
    results: dict[tuple[str, str], tuple[str | None, str, str | None]] = {}
    while pending:
        node = pending.pop()
        pending.extend(reversed(node["children"]))
        for field in node["attributes"]:
            if "resource_category" in field and field.get("semantic") != "unverified_text_resource":
                key = field["resource_category"], field["source_ref"]
                if key not in results:
                    results[key] = _resolve_reference(*key, resolve)
                value, status, diagnostic = results[key]
                field.update(value=value, parse_status=status)
                if diagnostic is None:
                    field.pop("diagnostic", None)
                else:
                    field["diagnostic"] = diagnostic
            if "diagnostic" in field:
                diagnostics.append({"code": field["diagnostic"], "definition_ref": node["definition_ref"],
                                    "attribute": field["name"]})


def _resolve_reference(category: str, key: str, resolve: Resolver | None) -> tuple[str | None, str, str | None]:
    if category == "text":
        scope, identifier = key.split("::")
        rule = _RESOURCE_IDS.get(scope)
        if rule is None:
            return None, "unsupported", "unknown_resource_category"
        if not rule.fullmatch(identifier):
            return None, "error", "invalid_resource_reference"
    if resolve is None:
        return None, "unresolved", "resource_not_resolved"
    try:
        value = resolve(category, key)
    except FileNotFoundError:
        value = None
    except OSError:
        return None, "unavailable", "resource_unavailable"
    return (None, "unresolved", "resource_not_resolved") if value is None else (value, "known", None)


def _parse_structure(path: str, raw: bytes, digest: str) -> dict:
    versions, prefixes, semantics, controls = _registries()
    source = {"path": path, "sha256": digest, "byte_length": len(raw), "encoding": None,
              "terminal_nul_bytes_removed": 0, "xml_parser": expat.EXPAT_VERSION, **versions}
    diagnostics: list[dict] = []
    definition = {"source": source, "root": None, "diagnostics": diagnostics}
    try:
        text = _decode(raw, source, diagnostics)
    except (UnicodeError, LookupError) as exc:
        source["parse_status"] = "error"
        diagnostics.append({"code": "encoding_error", "detail": str(exc)})
        return definition
    try:
        document = _parse_xml(text, f"{path}\x00{digest}\x00".encode("utf-8"), prefixes, semantics, controls)
    except (expat.ExpatError, ValueError) as exc:
        source["parse_status"] = "error"
        diagnostics.append({"code": "xml_error", "detail": str(exc)})
        return definition
    index, root = next((index, node) for index, node in enumerate(document) if node["type"] == "element")
    definition.update(root=root, before_root=document[:index], after_root=document[index + 1:])
    source["parse_status"] = "known"
    return definition


def parse_definition(path: str, raw: bytes, *, resolve: Resolver | None = None) -> dict:
    """Parse one source and keep its exact lexical attribute values."""
    definition = _parse_structure(_layout_path(path), raw, sha256(raw).hexdigest())
    _resolve_attributes(definition, resolve)
    return definition


class DefinitionSource:
    """Read a configured ZIP or layout directory and retain loaded source bytes.

    Use a new source after replacing the ZIP or changing the layout inventory.
    Edits to files in the indexed directory are visible on the next query.
    """

    def __init__(self, source: str | Path, *, resolve: Resolver | None = None):
        self._source = Path(source).resolve(strict=True)
        self._resolve = resolve
        self._kind = "directory" if self._source.is_dir() else "zip"
        self._entries: dict[str, tuple[str, str]] = {}
        self._raw: dict[str, bytes] = {}
        self._structures: dict[str, dict] = {}
        self._views: dict[str, tuple[tuple[str | None, str | None], str]] = {}
        self._directory_stamps: dict[str, tuple[Path, int, int, int]] = {}
        self._provenance = {"source_kind": self._kind, "source_id": self._source.name}
        if self._kind == "directory":
            entries = [p.relative_to(self._source).as_posix() for p in self._source.rglob("*") if p.is_file()]
        else:
            with self._source.open("rb") as stream:
                self._provenance["source_bundle_hash"] = file_digest(stream, "sha256").hexdigest()
            with ZipFile(self._source) as archive:
                entries = [item.filename for item in archive.infolist() if not item.is_dir()]
        for entry in entries:
            if entry.lower().endswith(".xui"):
                path = _layout_path(entry)
                key = path.casefold()
                if key in self._entries:
                    raise ValueError(f"Duplicate XUI source path: {entry!r}")
                self._entries[key] = path, entry

    def paths(self) -> tuple[str, ...]:
        return tuple(sorted(path for path, _entry in self._entries.values()))

    def raw(self, sha256: str) -> bytes:
        """Return the original bytes of a previously loaded definition."""
        return self._raw[sha256]

    def _directory_asset(self, entry: str) -> Path:
        actual = (self._source / entry).resolve(strict=True)
        if not actual.is_relative_to(self._source):
            raise ValueError(f"XUI source escapes the layout directory: {entry!r}")
        return actual

    def _resolve_reference(self, category: str, key: str) -> str | None:
        if category == "xui_template":
            entry = self._entries.get(key.casefold())
            if entry:
                if self._kind == "directory":
                    try:
                        self._directory_asset(entry[1])
                    except ValueError:
                        return None
                return entry[0]
        if self._resolve is not None:
            return self._resolve(category, key)
        return None

    def get(self, path: str, *, resource_version: str | None = None, language: str | None = None) -> dict:
        """Query a definition using a case-insensitive asset path."""
        key = _layout_path(path).casefold()
        if key not in self._entries:
            raise FileNotFoundError(path)
        canonical, entry = self._entries[key]
        context = resource_version, language
        if self._kind == "directory":
            asset = self._directory_asset(entry)
            stat = asset.stat()
            stamp = asset, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
            if self._directory_stamps.get(key) != stamp:
                raw = asset.read_bytes()
                digest = sha256(raw).hexdigest()
                if key not in self._structures or self._structures[key]["source"]["sha256"] != digest:
                    self._structures[key] = _parse_structure(canonical, raw, digest)
                    self._raw[digest] = raw
                    self._views.pop(key, None)
                self._directory_stamps[key] = stamp
        elif key not in self._structures:
            with ZipFile(self._source) as archive:
                raw = archive.read(entry)
            digest = sha256(raw).hexdigest()
            self._structures[key] = _parse_structure(canonical, raw, digest)
            self._raw[digest] = raw

        cached = self._views.get(key)
        if cached and cached[0] == context:
            return json.loads(cached[1])
        definition = deepcopy(self._structures[key])
        definition["source"].update(self._provenance, resource_version=resource_version, language=language)
        _resolve_attributes(definition, self._resolve_reference)
        self._views[key] = context, json.dumps(definition, ensure_ascii=False, separators=(",", ":"))
        return definition
