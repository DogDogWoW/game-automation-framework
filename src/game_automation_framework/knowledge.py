"""Optional integration with the task-scoped Knowledge API v1."""

import asyncio
import os
import re
from time import monotonic
from pathlib import Path
import sqlite3
from urllib.parse import quote, urlsplit

import httpx

from .contracts import ApiFault, load_json

_SESSION_ROUTE = "/api/v1/context/sessions"
_SCHEMA_VERSION = "1.0"
_MAX_BUNDLE_BYTES = 65536
_RESPONSE_ERRORS = (httpx.HTTPError, TimeoutError, TypeError, AttributeError, KeyError, ValueError, RecursionError)
_REFERENCE_FIELDS = ("knowledge_id", "revision", "package_id", "package_version", "projection", "source_refs", "content")


def package_inventory(envelope):
    """Check the package-list contract, independent of installed release numbers."""
    result = envelope.get("result") if isinstance(envelope, dict) else None
    items = result.get("items") if isinstance(result, dict) else None
    if not isinstance(items, list) or envelope.get("schema_version") != _SCHEMA_VERSION:
        raise ValueError("Incompatible knowledge package-list response")
    for item in items:
        if (not isinstance(item, dict) or type(item.get("active")) is not bool
                or not all(isinstance(item.get(k), str) and item[k] for k in ("id", "version"))):
            raise ValueError("Invalid knowledge package metadata")
    return result


class HttpKnowledgeProvider:
    def __init__(self, config, *, policies=None, transport=None):
        endpoint = urlsplit(config["base_url"])
        if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname
                or endpoint.username is not None or endpoint.query or endpoint.fragment):
            raise ApiFault("INVALID_ARGUMENT", "知识服务端点无效")
        self.client = httpx.AsyncClient(base_url=config["base_url"].rstrip("/"), transport=transport, trust_env=False)
        self.token = os.environ.get(config["token_env"])
        self.project = config["project_id"]
        self.inquiry_root = Path(config["inquiry_root"]) if config.get("inquiry_root") else None
        if self.inquiry_root and (not self.inquiry_root.is_absolute() or not self.inquiry_root.is_dir()):
            raise ApiFault("INVALID_ARGUMENT", "知识缺口目录必须是已建立的本机绝对路径")
        self.budget = config.get("token_budget", 1000)
        self.policies = policies or {}
        peak = max([self.budget, *(p.knowledge_tokens or 0 for p in self.policies.values())])
        self.response_limit = min(8 * 1024 * 1024, max(_MAX_BUNDLE_BYTES, peak * 12))
        self.mode = config.get("mode")
        self.projections = config.get("projection_overrides", {})
        self.timeout = config.get("timeout_ms", 1200) / 1000

    async def close(self):
        await self.client.aclose()

    async def _request(self, method, path, body=None, *, deadline):
        if not self.token:
            raise ApiFault("SOURCE_UNAVAILABLE", "知识服务凭证未配置")
        try:
            async with asyncio.timeout_at(min(deadline, monotonic() + self.timeout)):
                kwargs = {"json": {"schema_version": _SCHEMA_VERSION, **body}} if body is not None else {}
                async with self.client.stream(method, path, headers={"Authorization": f"Bearer {self.token}"},
                                              **kwargs) as response:
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > self.response_limit:
                            raise ValueError("Knowledge response exceeded supported limits")
                        content.extend(chunk)
                envelope = load_json(bytes(content))
                if envelope["schema_version"] != _SCHEMA_VERSION:
                    raise ValueError("Invalid knowledge response version")
                if response.is_error:
                    error = envelope.get("error", {})
                    code = error.get("code", "")
                    details = {"knowledge_code": code} if re.fullmatch(r"[a-z0-9_]{1,64}", code) else {}
                    if code == "unresolved_activation":
                        details["activation"] = error.get("details", {})
                    raise ApiFault("SOURCE_UNAVAILABLE", "知识服务拒绝请求", details)
                response.raise_for_status()
                if not isinstance(envelope["result"], dict):
                    raise ValueError("Invalid knowledge result")
                return envelope["result"]
        except _RESPONSE_ERRORS as error:
            raise ApiFault("SOURCE_UNAVAILABLE", "无法获取知识上下文") from error

    async def start(self, *, task_id, scope, deadline, policy_ref=None):
        policy = self.policies.get(policy_ref)
        budget = policy.knowledge_tokens if policy and policy.knowledge_tokens else self.budget
        session = await self._request("POST", _SESSION_ROUTE, {
            "task_id": task_id, "scope": scope, "token_budget": budget, "project_id": self.project,
        }, deadline=deadline)
        try:
            return HttpKnowledgeContext(self, session, scope, budget=budget, policy=policy)
        except _RESPONSE_ERRORS as error:
            raise ApiFault("SOURCE_UNAVAILABLE", "知识会话身份无效") from error

    async def collect(self, *, task_id, query, scope, mandatory, optional, deadline):
        context = await self.start(task_id=task_id, scope=scope, deadline=deadline)
        try:
            return await context.expand(query=query, mandatory=mandatory, optional=optional, deadline=deadline)
        finally:
            await context.close()


class HttpKnowledgeContext:
    def __init__(self, provider, session, scope, *, budget=None, policy=None):
        self.budget = budget or getattr(provider, "budget", 1000)
        self.layered = bool(policy and policy.reasoning_effort)
        self.provider = provider
        self.session_id = session["session_id"]
        self.owner = session["owner_principal_id"]
        self.generation = session["generation"]
        self.revision = session["context_revision"]
        if (not isinstance(self.session_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", self.session_id)
                or not isinstance(self.owner, str) or not self.owner or type(self.generation) is not int
                or self.generation < 1 or type(self.revision) is not int or self.revision != 0 or session["scope"] != scope):
            raise ValueError("Unexpected knowledge session identity")
        self.route = f"{_SESSION_ROUTE}/{quote(self.session_id, safe='')}"
        self.scope = scope
        self.bundle = None
        self.missing_optional_ids = []
        self.last_query = None
        self.required = set()
        self.projection_cache = {} if self.layered else None

    async def authorize(self, deadline):
        if self.layered and self.bundle:
            current = await self.provider._request("GET", f"{self.route}/bundle?revision={self.revision}",
                                                   deadline=deadline)
            if any(current.get(k) != self.bundle.get(k) for k in (
                "session_id", "generation", "scope", "context_revision", "knowledge_references"
            )):
                self.projection_cache.clear()
                raise ApiFault("STALE_CONTEXT", "知识授权或可用修订已变化")

    def recheck(self):
        if not self.bundle or not os.getenv("DNF_KNOWLEDGE_CORRECTIONS") or self.scope.get("game_id") != "dnf":
            return set()
        from automation_knowledge_system.corrections import blocked_ids
        refs = self.bundle["knowledge_references"]
        try:
            removed = blocked_ids(refs, game_version=self.scope["game_version"], build=self.scope.get("client_build"))
        except (OSError, KeyError, ValueError) as exc:
            raise ApiFault("SOURCE_UNAVAILABLE", "无法确认知识停用状态") from exc
        if removed & self.required:
            raise ApiFault("SOURCE_UNAVAILABLE", "任务必需知识已被停用", {"missing_ids": sorted(removed & self.required)})
        if removed:
            if self.projection_cache is not None:
                self.projection_cache.clear()
            self.bundle = dict(self.bundle, knowledge_references=[r for r in refs if r["knowledge_id"] not in removed])
            self.missing_optional_ids = sorted(set(self.missing_optional_ids) | removed)
        return removed

    async def expand(self, *, query, mandatory=(), optional=(), excluded=(), skill_ids=(), deadline,
                     expand_detail=False):
        try:
            options = {}
            if self.provider.mode or self.layered:
                options["mode"] = "automatic" if expand_detail and not optional else self.provider.mode or "explicit"
            projections = {key: self.provider.projections[key] for key in (*mandatory, *optional)
                           if key in self.provider.projections}
            if self.layered:
                for key in optional:
                    if key == "dnf.world.shared.basics":
                        projections.setdefault(key, "summary")
                    elif key.startswith(("dnf.shared.", "dnf.topic.", "dnf.world.")):
                        projections.setdefault(key, "detailed")
            if expand_detail:
                projections.update({key: "detailed" if key.startswith(("dnf.shared.", "dnf.profile.", "dnf.topic.", "dnf.world."))
                                    else "operational" for key in optional})
            if projections:
                options["projection_overrides"] = projections
            identity = (query, tuple(mandatory), tuple(optional), tuple(excluded), tuple(skill_ids), options)
            if identity == self.last_query and self.bundle is not None:
                await self.authorize(deadline)
                self.recheck()
                return [{k: i[k] for k in (*_REFERENCE_FIELDS, "depends_on") if k in i}
                        for i in self.bundle["knowledge_references"]]
            expected = self.revision + 1
            result = await self.provider._request("POST", f"{self.route}/expand", {
                "revision": self.revision, "query": query, "scope": self.scope, "mandatory_ids": list(mandatory),
                "explicit_ids": list(optional), "excluded_ids": list(excluded), "skill_ids": list(skill_ids),
                "token_budget": self.budget, **options,
            }, deadline=deadline)
            if result["context_revision"] != expected:
                raise ValueError("Knowledge session revision did not advance")
            self.revision = expected
            bundle = await self.provider._request("GET", f"{self.route}/bundle?revision={expected}", deadline=deadline)
            if (bundle["session_id"] != self.session_id or bundle["context_revision"] != expected
                    or bundle["generation"] != self.generation or bundle["scope"] != self.scope):
                raise ValueError("Knowledge bundle changed identity, version or scope")
            references = bundle["knowledge_references"]
            tokens = bundle["token_usage"]
            if (not isinstance(references, list) or len(references) > 128
                    or type(tokens["estimated"]) is not int or type(tokens["budget"]) is not int
                    or not 0 <= tokens["estimated"] <= tokens["budget"] <= self.budget):
                raise ValueError("Invalid knowledge references or budget")
            projected = [{key: item[key] for key in (*_REFERENCE_FIELDS, "depends_on") if key in item}
                         for item in references]
            if (len({row.get("knowledge_id") for row in projected}) != len(projected)
                    or any(not set(_REFERENCE_FIELDS) <= row.keys() for row in projected)):
                raise ValueError("Incomplete knowledge reference")
            available = {item["knowledge_id"] for item in projected if item["content"]}
            if missing := sorted(set(mandatory) - available):
                raise ApiFault("SOURCE_UNAVAILABLE", "缺少任务必需知识", {"missing_ids": missing})
            if self.projection_cache is not None:
                for key in self.projection_cache.keys() - available:
                    del self.projection_cache[key]
            self.bundle = bundle
            self.required = set(mandatory) | {r["knowledge_id"] for r in references if r.get("priority") == "mandatory"}
            self.last_query = identity
            self.missing_optional_ids = sorted(set(optional) - available)
            removed = self.recheck()
            return [r for r in projected if r["knowledge_id"] not in removed]
        except _RESPONSE_ERRORS as error:
            raise ApiFault("SOURCE_UNAVAILABLE", "知识上下文契约不匹配") from error

    def metadata(self):
        return {**{key: self.bundle[key] for key in ("context_revision", "generation", "token_usage")},
                "missing_optional_ids": self.missing_optional_ids}

    async def usage(self, attempt_id, usage, *, deadline):
        tokens = tuple(usage.get(key) for key in ("input_tokens", "output_tokens"))
        if all(type(value) is int and value >= 0 for value in tokens):
            await self.provider._request("POST", f"{self.route}/usage", {
                "revision": self.bundle["context_revision"], "event_id": attempt_id, "actual_tokens": sum(tokens),
            }, deadline=deadline)

    async def close(self):
        try:
            await self.provider._request("POST", f"{self.route}/close", {}, deadline=monotonic() + 0.15)
        except ApiFault:
            pass


def knowledge_requirements(registration, request):
    skill = request.get("skill_knowledge", {})
    mandatory = tuple(dict.fromkeys((*registration.mandatory_knowledge, *skill.get("mandatory_ids", ()))))
    optional = tuple(dict.fromkeys((*registration.optional_knowledge, *skill.get("optional_ids", ()))))
    if os.getenv("DNF_DEV_DOMAIN"):
        from .dev_domain import shared_key
        shared = shared_key(registration.descriptor["name"])
        if shared and shared not in (*mandatory, *optional, *skill.get("excluded_ids", ())):
            optional = (*optional, shared)
    return mandatory, optional, skill.get("excluded_ids", ()), (skill["skill_id"],) if skill else ()


async def collect_for_registration(ctx, registration, request, *, include_optional, deadline, expansion=None):
    mandatory, optional, excluded, skill_ids = knowledge_requirements(registration, request)
    if not mandatory and not include_optional:
        return []
    runtime = ctx.runtime
    if runtime.knowledge is None:
        if mandatory:
            raise ApiFault("SOURCE_UNAVAILABLE", "任务依赖必需知识", {"missing_ids": list(mandatory)})
        return []
    scope = {**ctx.target_description.get("knowledge_scope", {}), **runtime.knowledge_scope}
    policies = getattr(runtime.knowledge, "policies", {})
    policy = policies.get(request.get("policy_ref"))
    layered_dnf = scope.get("game_id") == "dnf" and policy and policy.reasoning_effort
    if (os.getenv("DNF_DEV_DOMAIN") or layered_dnf) and ctx.target_description.get("build"):
        scope["client_build"] = ctx.target_description["build"]
    query = request.get("description") or registration.descriptor["summary"]
    if expansion is not None:
        optional = tuple(dict.fromkeys((*optional, *expansion.get("knowledge_ids", ()))))
        query = expansion["query"]
    if not include_optional:
        optional = ()
    try:
        if ctx.knowledge_context is None:
            opts = {"policy_ref": request.get("policy_ref")} if isinstance(runtime.knowledge, HttpKnowledgeProvider) else {}
            ctx.knowledge_context = await runtime.knowledge.start(task_id=ctx.run_id, scope=scope, deadline=deadline, **opts)
        context = ctx.knowledge_context
        if context.scope != scope:
            raise ApiFault("STALE_CONTEXT", "任务知识作用域已经改变")
        extra = {}
        layered = isinstance(context, HttpKnowledgeContext) and context.layered
        if layered and include_optional and scope.get("game_id") == "dnf":
            from .dev_domain import layered_keys
            keys = layered_keys(registration.descriptor["name"], scope["game_version"])
            optional = tuple(dict.fromkeys((*optional, *(k for k in keys if k not in excluded))))
        ticket = None
        explicit = isinstance(context, HttpKnowledgeContext) and (context.provider.mode or layered)
        if explicit and expansion is not None:
            extra["expand_detail"] = True
            optional = tuple(dict.fromkeys(expansion.get("knowledge_ids", ())))
        if explicit and include_optional and context.provider.inquiry_root and scope.get("game_id") == "dnf":
            from automation_knowledge_system.maintenance import inquiries
            root = context.provider.inquiry_root
            version, build = scope.get("game_version"), scope.get("client_build")
            if build and inquiries.BUILDS.get(version) == build:
                goal = registration.descriptor["name"]
                identity = version, build, context.provider.project, context.owner, goal
                group = inquiries.audience(*identity)
                if expansion is None:
                    hints = await asyncio.to_thread(inquiries.supplements, root, group)
                    optional = tuple(dict.fromkeys((*optional, *(k for k in hints if k not in excluded))))
                else:
                    ticket = inquiries.identity(*identity, query, optional)
                    previous = {r["knowledge_id"]: r["content"] for r in (context.bundle or {}).get("knowledge_references", ())}
                    approved = await asyncio.to_thread(inquiries.approved, root, ticket)
                    hints = optional or inquiries.routes(version, query)
                    optional = tuple(dict.fromkeys(k for k in (approved, *hints) if k and k not in excluded))
        references = await context.expand(query=query, mandatory=mandatory, optional=optional, excluded=excluded,
                                          skill_ids=skill_ids, deadline=deadline, **extra)
        if ticket:
            extra_ids = [r["knowledge_id"] for r in references if r["content"]
                         and previous.get(r["knowledge_id"]) != r["content"]]
            requested = set(expansion.get("knowledge_ids", ()))
            available = {r["knowledge_id"] for r in references if r["content"]}
            if ((not extra_ids and not approved) or requested - available or approved and approved not in available):
                await asyncio.to_thread(inquiries.record, root, ticket, version, build, goal, query, sorted(requested),
                                        group=group)
                ctx.save("knowledge_gap", dict(ticket=ticket, version=version, build=build, goal=goal))
    except (OSError, sqlite3.Error) as error:
        raise ApiFault("SOURCE_UNAVAILABLE", "知识复查队列不可用") from error
    except ApiFault as error:
        ctx.save("knowledge_unavailable", {"code": error.code, "details": error.details})
        if mandatory or expansion is not None:
            raise
        if ctx.knowledge_context is not None:
            ctx.knowledge_context.bundle = None
        return []
    ctx.save("knowledge_context", {
        "authority": "reference", "scope": scope, "session_id": context.session_id, "principal_id": context.owner,
        **context.metadata(),
        "references": context.bundle["knowledge_references"],
    })
    return references
