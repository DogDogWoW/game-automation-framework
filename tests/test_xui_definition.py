import json
import os
from collections import Counter
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest

from game_automation_framework.xui.definition import DefinitionSource, parse_definition


def _elements(node):
    if node["type"] == "element":
        yield node
        for child in node["children"]:
            yield from _elements(child)


def _attributes(node):
    return {attribute["name"]: attribute for attribute in node["attributes"]}


def test_xui_archive_audit(tmp_path):
    """Check the XML inventory using a synthetic archive or an explicit external baseline."""
    archive = os.environ.get("GAME_AUTOMATION_XUI_SAMPLE_ZIP")
    if archive:
        baseline = Path(archive).with_suffix(".audit.json")
        audit = json.loads(baseline.read_text(encoding="utf-8"))
    else:
        archive = tmp_path / "layouts.zip"
        xml = '<?xml version="1.0" encoding="UTF-8"?><ROOT><CNButton ID="STR:demo"/></ROOT>\0'
        raw = xml.encode("utf-16-le")
        with ZipFile(archive, "w") as bundle:
            bundle.writestr("UI/Example.xui", raw)
        audit = {
            "files": [{"path": "UI/Example.xui", "bytes": len(raw), "sha256": sha256(raw).hexdigest()}],
            "archive_sha256": sha256(archive.read_bytes()).hexdigest(),
            "xui_file_count": 1, "xui_total_bytes": len(raw), "xml_element_count": 2,
            "distinct_xml_element_names": 2, "indexed_control_tag_count": 1,
            "additional_observed_element_names": ["ROOT"],
        }
    source = DefinitionSource(archive)
    catalog = json.loads((Path(__file__).parents[1] / "src/game_automation_framework/contracts"
                          / "xui-control-types.json").read_text(encoding="utf-8"))
    names = Counter()
    indexed = set()
    bytes_seen = 0
    assert source.paths() == tuple(sorted(entry["path"] for entry in audit["files"]))
    assert len(source.paths()) == audit["xui_file_count"]
    with ZipFile(archive) as original:
        for entry in audit["files"]:
            definition = source.get(entry["path"])
            metadata = definition["source"]
            raw = source.raw(metadata["sha256"])
            assert raw == original.read(entry["path"])
            assert sha256(raw).hexdigest() == metadata["sha256"] == entry["sha256"]
            assert len(raw) == metadata["byte_length"] == entry["bytes"]
            assert metadata["source_bundle_hash"] == audit["archive_sha256"]
            assert metadata["parse_status"] == "known"
            assert metadata["encoding"] == "utf-16-le"
            assert metadata["encoding_basis"] == "utf16_signature"
            assert metadata["declared_encoding"] == "UTF-8"
            assert metadata["terminal_nul_bytes_removed"] == 2
            bytes_seen += len(raw)
            elements = list(_elements(definition["root"]))
            # Compare the structure and XML-decoded attribute order independently.
            xml = ElementTree.fromstring(raw.decode("utf-16-le").removesuffix("\x00"))
            assert [(node["name"], [(a["name"], a["decoded"]) for a in node["attributes"]],
                     [child["name"] for child in node["children"] if child["type"] == "element"])
                    for node in elements] == [
                        (node.tag, list(node.attrib.items()), [child.tag for child in node])
                        for node in xml.iter()]
            names.update(node["name"] for node in elements)
            indexed.update(node["name"] for node in elements if node.get("indexed_control"))
    assert bytes_seen == audit["xui_total_bytes"]
    assert sum(names.values()) == audit["xml_element_count"]
    assert len(names) == audit["distinct_xml_element_names"]
    assert len(indexed) == audit["indexed_control_tag_count"]
    assert indexed == set(names) & {entry["tag"] for entry in catalog["indexed_control_tags"]}
    assert set(names) - indexed == set(audit["additional_observed_element_names"])


def test_xui_order_and_lexical_content():
    """mixed content, original values, namespaces and structural references."""
    raw = (b'<?before info?><ROOT z="x&#x20;y\n\t &amp;" xmlns:p="urn:test" p:k=\'STR:value\' '
           b'a="1">left<!--m--><![CDATA[c<&>]]><![CDATA[]]><?do thing?>&#x4E2D;'
           b'<p:Other ID="STR:0"/><p:Other ID="STR:0"/><B><p:Other ID="STR:0"/></B>end'
           b'</ROOT><!--after-->')
    definition = parse_definition("ui/mixed.xui", raw)
    root = definition["root"]
    assert [attribute["name"] for attribute in root["attributes"]] == ["z", "xmlns:p", "p:k", "a"]
    attrs = _attributes(root)
    assert attrs["z"]["raw"] == "x&#x20;y\n\t &amp;"
    assert attrs["z"]["decoded"] == "x y   &"
    assert attrs["xmlns:p"]["value"] == "urn:test"
    assert attrs["p:k"]["namespace_uri"] == "urn:test"
    assert [(n["type"], n.get("text", n.get("name"))) for n in root["children"]] == [
        ("text", "left"), ("comment", "m"), ("cdata", "c<&>"), ("cdata", ""),
        ("processing_instruction", "thing"), ("text", "中"), ("element", "p:Other"),
        ("element", "p:Other"), ("element", "B"), ("text", "end")]
    assert definition["before_root"][0]["target"] == "before"
    assert definition["after_root"][0]["text"] == "after"
    assert [n["namespace_uri"] for n in root["children"][6:8]] == ["urn:test", "urn:test"]
    refs = [node["definition_ref"] for node in _elements(root)]
    assert len(set(refs)) == len(refs) == 5
    assert definition == parse_definition("ui/mixed.xui", raw)
    assert parse_definition("ui/elsewhere.xui", raw)["root"]["definition_ref"] != refs[0]
    assert parse_definition("ui/mixed.xui", raw + b"\n")["root"]["definition_ref"] != refs[0]


@pytest.mark.parametrize(("raw", "encoding", "basis"), [
    (b'\xef\xbb\xbf<ROOT/>', "utf-8", "bom"),
    ('<ROOT/>'.encode("utf-16"), "utf-16-le", "bom"),
    ('<ROOT/>'.encode("utf-16-be"), "utf-16-be", "utf16_signature"),
    (b'<?xml version="1.0" encoding="iso-8859-1"?><ROOT a="\xe9"/>', "iso-8859-1", "xml_declaration"),
    (b'<ROOT/>', "utf-8", "xml_default"),
])
def test_xui_encoding_evidence(raw, encoding, basis):
    definition = parse_definition("encoding.xui", raw)
    assert definition["diagnostics"] == []
    assert definition["root"]["name"] == "ROOT"
    assert definition["source"]["encoding"] == encoding
    assert definition["source"]["encoding_basis"] == basis


@pytest.mark.parametrize(("raw", "code"), [
    (b"<ROOT>\xff</ROOT>", "encoding_error"),
    (b"<ROOT A='1' A='2'/>", "xml_error"),
    (b'<ROOT xmlns:p="urn" xmlns:q="urn" p:x="1" q:x="2"/>', "xml_error"),
    (b"<ROOT>\x00</ROOT>", "xml_error"),
    (b'<!DOCTYPE ROOT SYSTEM "file:///sensitive"><ROOT/>', "xml_error"),
    (b'<!DOCTYPE ROOT [<!ENTITY local "hi">]><ROOT>&local;</ROOT>', "xml_error"),
    (("<ROOT/>" + "\x00\x00").encode("utf-16-le"), "xml_error"),
])
def test_xui_errors_preserve_source(raw, code):
    definition = parse_definition("invalid.xui", raw)
    assert definition["root"] is None
    assert definition["source"]["sha256"] == sha256(raw).hexdigest()
    assert definition["source"]["parse_status"] == "error"
    assert definition["diagnostics"][-1]["code"] == code


@pytest.mark.parametrize(("lexical", "value", "type_", "status"), [
    ("NUM:-125", -125, "integer", "known"),
    ("NUM:.125e1", 1.25, "number", "known"),
    ("NUM:0", 0, "integer", "known"),
    ("NUM:2.5", 2.5, "number", "known"),
    ("NUM:NaN", None, None, "error"),
    ("NUM:Infinity", None, None, "error"),
    ("NUM:1e309", None, None, "error"),
    ("NUM:9223372036854775808", None, None, "error"),
    ("BOOL:false", False, "boolean", "known"),
    ("BOOL:true", True, "boolean", "known"),
    ("BOOL:True", True, "boolean", "known"),
    ("BOOL:yes", None, None, "error"),
    ("VECTOR:0, 339", [0, 339], "vector", "known"),
    ("VECTOR:1, 2, 3", None, None, "error"),
    ("VECTOR:1, 2oops", None, None, "error"),
    ("VECTOR2F:0.854321987654321, 0", [0.854321987654321, 0.0], "vector2f", "known"),
    ("VECTOR2F:0.85", None, None, "error"),
    ("INTVECTOR:6, 120, 138, 280", [6, 120, 138, 280], "intvector", "known"),
    ("INTVECTOR:6, 120.0", None, None, "error"),
    ("COLOR:255, 100, 0", [255, 100, 0], "color", "known"),
    ("COLOR:255, 100, 0, 1", None, None, "error"),
    ("1.0", "1.0", "string", "known"),
    ("1.0.0.1", "1.0.0.1", "string", "known"),
    ("STR:", "", "string", "known"),
    ("OTHER2:11", None, "unknown", "unsupported"),
])
def test_xui_typed_values(lexical, value, type_, status):
    """known forms, rejected values and no-prefix strings."""
    raw = f'<ROOT attr="{lexical}"/>'.encode()
    definition = parse_definition("value.xui", raw)
    attr = definition["root"]["attributes"][0]
    assert (attr["raw"], attr["decoded"], attr["value"], attr["parse_status"]) == (lexical, lexical, value, status)
    if type_:
        assert attr["value_type"] == type_
    if status != "known":
        assert definition["diagnostics"][-1]["code"] == ("unknown_prefix" if status == "unsupported" else "invalid_value")


def test_xui_resource_resolution_is_scoped_to_supported_categories():
    """only registered semantic candidates may query the resolver."""
    calls = []

    def resolve(category, reference):
        calls.append((category, reference))
        if (category, reference) == ("text", "99::21070"):
            return "出售"
        if reference == "99::123":
            raise OSError("resource read failed")
        return None

    raw = (b'<ROOT><CNButton ButtonName="STR:&lt;99::21070&gt;" ID="STR:20"/>'
           b'<CNButton ButtonName="STR:&lt;99::21070&gt;" ID="STR:&lt;99::21070&gt;"/>'
           b'<CNUIControlText string="STR:&lt;99::13144&gt;"/>'
           b'<CNUIControlText string="STR:disabled"/>'
           b'<CNUIControlText string="STR:&lt;99::notNumeric&gt;"/>'
           b'<CNButton ButtonName="STR:&lt;777::30&gt;"/>'
           b'<CNButton ButtonName="STR:&lt;99::123&gt;"/>'
           b'<CNTab ButtonName="STR:&lt;20::inventory_main_tab02&gt;"/>'
           b'<CNList LineXui="STR:UI/Chat/ChatPeerListItem.xui"/></ROOT>')
    children = parse_definition("resources.xui", raw, resolve=resolve)["root"]["children"]
    sale = _attributes(children[0])["ButtonName"]
    assert (sale["value"], sale["source"], sale["source_ref"], sale["parse_status"]) == (
        "出售", "resource", "99::21070", "known")
    assert _attributes(children[1])["ID"]["value"] == "<99::21070>"
    attr_list = [node["attributes"][0] for node in children[2:]]
    assert [(attr["value"], attr["parse_status"]) for attr in attr_list] == [
        (None, "unresolved"), ("disabled", "known"), (None, "error"), (None, "unsupported"),
        (None, "unavailable"), (None, "unresolved"), (None, "unresolved")]
    assert calls == [("text", "99::21070"), ("text", "99::13144"), ("text", "99::123"),
                     ("xui_template", "UI/Chat/ChatPeerListItem.xui")]


@pytest.mark.parametrize("zip_source", [False, True])
def test_xui_definition_source_lookup_archives_bytes_and_invalidates_resources(tmp_path, zip_source):
    layout = (b'<ROOT><CNList LineXui="STR:ui/templates/Line.xui"/>'
              b'<CNButton ButtonName="STR:&lt;99::21070&gt;"/></ROOT>')
    layouts = {"UI/Main.xui": layout, "UI/Templates/Line.xui": b"<CNList/>"}
    if zip_source:
        source_path = tmp_path / "layouts.zip"
        with ZipFile(source_path, "w") as archive:
            for path, raw in layouts.items():
                archive.writestr(path, raw)
    else:
        source_path = tmp_path / "layouts"
        for path, raw in layouts.items():
            destination = source_path / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)

    label = ["出售"]
    source = DefinitionSource(source_path, resolve=lambda _category, _key: label[0])
    assert source.paths() == tuple(layouts)
    initial = source.get("ui\\main.xui", resource_version="base", language="zh")
    assert source.raw(initial["source"]["sha256"]) == layout
    line, button = initial["root"]["children"]
    assert _attributes(line)["LineXui"]["value"] == "UI/Templates/Line.xui"
    assert _attributes(button)["ButtonName"]["value"] == "出售"
    label[0] = "Sell"
    button["attributes"][0]["value"] = "mutated"
    again = source.get("UI/Main.xui", resource_version="base", language="zh")
    assert _attributes(again["root"]["children"][1])["ButtonName"]["value"] == "出售"
    english = source.get("UI/Main.xui", resource_version="base", language="en")
    assert _attributes(english["root"]["children"][1])["ButtonName"]["value"] == "Sell"
    label[0] = "Sell item"
    updated = source.get("UI/Main.xui", resource_version="next", language="en")
    assert _attributes(updated["root"]["children"][1])["ButtonName"]["value"] == "Sell item"
    assert updated["root"]["definition_ref"] == initial["root"]["definition_ref"]

    with pytest.raises(FileNotFoundError):
        source.get("UI/Missing.xui")
    for invalid in ("../Main.xui", "Z" + ":/Main.xui", "/Main.xui", "UI/../Main.xui", "UI/file.txt"):
        with pytest.raises(ValueError):
            source.get(invalid)


def test_xui_directory_refresh_keeps_archived_bytes(tmp_path):
    file = tmp_path / "Root.xui"
    old_raw = b'<ROOT ID="STR:1"/>'
    new_raw = b'<ROOT ID="STR:2"/>'
    file.write_bytes(old_raw)
    source = DefinitionSource(tmp_path)
    old = source.get("ROOT.XUI")
    stat = file.stat()
    file.write_bytes(new_raw)
    os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    new = source.get("Root.xui")
    assert old["root"]["definition_ref"] != new["root"]["definition_ref"]
    assert _attributes(new["root"])["ID"]["value"] == "2"
    assert source.raw(old["source"]["sha256"]) == old_raw
    assert source.raw(new["source"]["sha256"]) == new_raw
