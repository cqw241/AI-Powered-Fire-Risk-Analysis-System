"""Manifest-driven loading for declarative risk packs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal, Sequence

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
)

from fire_safety import RESOURCE_ROOT
from fire_safety.schemas import LegalRelation, NonEmptyStr, RiskPriority

LEGAL_DATA_DIR = RESOURCE_ROOT / "data" / "legal"
RISK_PACKS_DIR = LEGAL_DATA_DIR / "risk_packs"
MANIFEST_FILENAME = "manifest.json"
ISSUE_CODES_FILENAME = "issue_codes.json"
RULE_BINDINGS_FILENAME = "rule_bindings.json"
CLAUSES_FILENAME = "clauses.json"


class RuleDataError(ValueError):
    """Raised when declarative rule data cannot be loaded or validated."""


class RiskPackManifest(BaseModel):
    """Metadata controlling discovery and enablement of one risk pack."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"]
    pack_id: NonEmptyStr
    version: NonEmptyStr
    catalog_id: NonEmptyStr
    enabled: StrictBool


class IssueCodeDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: NonEmptyStr
    display_name: NonEmptyStr
    definition: NonEmptyStr
    default_priority: RiskPriority
    default_action: NonEmptyStr


class RuleBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    binding_id: NonEmptyStr
    issue_code: NonEmptyStr
    clause_id: NonEmptyStr
    priority: Annotated[StrictInt, Field(gt=0)]
    relation: LegalRelation
    missing_conditions: list[NonEmptyStr]


class PenaltyBinding(BaseModel):
    """Overlay linking a resolved legal clause to a legal-liability clause."""

    model_config = ConfigDict(extra="forbid")

    binding_id: NonEmptyStr
    issue_code: NonEmptyStr
    legal_clause_id: NonEmptyStr
    penalty_clause_id: NonEmptyStr
    priority: Annotated[StrictInt, Field(gt=0)]
    missing_conditions: list[NonEmptyStr]


class Clause(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clause_id: NonEmptyStr
    source_name: NonEmptyStr
    source_code: NonEmptyStr
    clause_number: NonEmptyStr
    clause_text: NonEmptyStr
    effective: bool
    verified_at: NonEmptyStr
    verification_source: NonEmptyStr
    engineering_note: NonEmptyStr


class RuleCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: NonEmptyStr
    catalog_id: NonEmptyStr
    issue_codes: tuple[IssueCodeDefinition, ...]
    pack_versions: dict[str, str] = Field(default_factory=dict)
    bindings: tuple[RuleBinding, ...]
    penalty_bindings: tuple[PenaltyBinding, ...] = ()
    clauses: tuple[Clause, ...]

    def snapshot(self) -> "RuleCatalog":
        """Validate injected and potentially edited catalogs before sending an image."""
        try:
            catalog = RuleCatalog.model_validate(self.model_dump())
            _validate_catalog(catalog)
            return catalog
        except (TypeError, ValueError, KeyError) as exc:
            raise RuleDataError("无效的规则目录") from exc


class _LoadedRiskPack(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest: RiskPackManifest
    issue_codes: tuple[IssueCodeDefinition, ...]
    bindings: tuple[RuleBinding, ...]
    penalty_bindings: tuple[PenaltyBinding, ...]
    clauses: tuple[Clause, ...]


def load_risk_pack_catalog(root: str | Path = RISK_PACKS_DIR) -> RuleCatalog:
    """Discover enabled risk packs below ``root`` and merge them into one catalog."""

    root_path = Path(root)
    try:
        manifest_paths = sorted(
            root_path.glob(f"*/{MANIFEST_FILENAME}"), key=lambda path: path.parent.name
        )
    except OSError as exc:
        raise RuleDataError(f"无法扫描 Risk Pack 目录：{root_path}") from exc
    if not manifest_paths:
        raise RuleDataError(f"Risk Pack 目录中未发现 manifest.json：{root_path}")

    manifests = [_load_manifest(path) for path in manifest_paths]
    _validate_unique_with_sources(
        [
            (manifest.pack_id, path.parent.name)
            for path, manifest in zip(manifest_paths, manifests, strict=True)
        ],
        "pack_id",
    )
    enabled = [
        _load_enabled_pack(path.parent, manifest)
        for path, manifest in zip(manifest_paths, manifests, strict=True)
        if manifest.enabled
    ]
    if not enabled:
        raise RuleDataError(f"Risk Pack 目录中没有已启用的规则包：{root_path}")

    _validate_pack_item_uniqueness(enabled, "issue_codes", "code")
    _validate_pack_item_uniqueness(enabled, "bindings", "binding_id")
    _validate_pack_item_uniqueness(enabled, "penalty_bindings", "binding_id")
    _validate_pack_item_uniqueness(enabled, "clauses", "clause_id")

    catalog_id = "+".join(pack.manifest.catalog_id for pack in enabled)
    pack_ids = ", ".join(pack.manifest.pack_id for pack in enabled)
    try:
        catalog = RuleCatalog(
            issue_codes=tuple(item for pack in enabled for item in pack.issue_codes),
            bindings=tuple(item for pack in enabled for item in pack.bindings),
            penalty_bindings=tuple(item for pack in enabled for item in pack.penalty_bindings),
            clauses=tuple(item for pack in enabled for item in pack.clauses),
            schema_version="1.0",
            catalog_id=catalog_id,
            pack_versions={p.manifest.pack_id: p.manifest.version for p in enabled},
        )
        _validate_catalog(catalog)
        return catalog
    except ValueError as exc:
        raise RuleDataError(f"Risk Pack 合并后结构或引用无效（{pack_ids}）：{exc}") from exc


def _load_manifest(path: Path) -> RiskPackManifest:
    payload = _read_json(path, path.parent.name)
    try:
        return RiskPackManifest.model_validate(payload)
    except ValidationError as exc:
        raise RuleDataError(f"Risk Pack manifest 无效（{path.parent.name}）：{exc}") from exc


def _load_enabled_pack(directory: Path, manifest: RiskPackManifest) -> _LoadedRiskPack:
    context = f"Risk Pack {manifest.pack_id}"
    try:
        binding_payload = _read_json(directory / RULE_BINDINGS_FILENAME, context)
        return _LoadedRiskPack.model_validate(
            {
                "manifest": manifest,
                "issue_codes": _read_json(directory / ISSUE_CODES_FILENAME, context)["issue_codes"],
                "bindings": binding_payload["bindings"],
                "penalty_bindings": binding_payload.get("penalty_bindings", []),
                "clauses": _read_json(directory / CLAUSES_FILENAME, context)["clauses"],
            }
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RuleDataError(f"{context} 数据结构无效：{exc}") from exc


def _read_json(path: Path, context: str) -> dict:
    try:
        with Path(path).open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuleDataError(f"无法读取 {context} JSON 文件：{path}") from exc


def _validate_catalog(catalog: RuleCatalog) -> None:
    _validate_unique(catalog.issue_codes, "code")
    _validate_unique(catalog.bindings, "binding_id")
    _validate_unique(catalog.penalty_bindings, "binding_id")
    _validate_binding_id_namespace(catalog.bindings, catalog.penalty_bindings)
    _validate_unique(catalog.clauses, "clause_id")
    for clause in catalog.clauses:
        if clause.clause_id.split("-", 1)[0] != clause.source_code:
            raise ValueError(f"clause id prefix does not match source_code: {clause.clause_id}")
    issue_set = {item.code for item in catalog.issue_codes}
    clause_set = {item.clause_id for item in catalog.clauses}
    legal_binding_pairs = {(binding.issue_code, binding.clause_id) for binding in catalog.bindings}
    for binding in catalog.bindings:
        if binding.issue_code not in issue_set:
            raise ValueError(f"binding references unknown issue code: {binding.issue_code}")
        if binding.clause_id not in clause_set:
            raise ValueError(f"binding references unknown clause: {binding.clause_id}")
    for binding in catalog.penalty_bindings:
        if binding.issue_code not in issue_set:
            raise ValueError(f"penalty binding references unknown issue code: {binding.issue_code}")
        if binding.legal_clause_id not in clause_set:
            raise ValueError(
                f"penalty binding references unknown legal clause: {binding.legal_clause_id}"
            )
        if binding.penalty_clause_id not in clause_set:
            raise ValueError(
                f"penalty binding references unknown penalty clause: {binding.penalty_clause_id}"
            )
        if (binding.issue_code, binding.legal_clause_id) not in legal_binding_pairs:
            raise ValueError(
                "penalty binding has no matching legal binding: "
                f"{binding.issue_code} + {binding.legal_clause_id}"
            )
        if binding.legal_clause_id == binding.penalty_clause_id:
            raise ValueError("penalty binding must point to a distinct penalty clause")


def _validate_binding_id_namespace(
    bindings: Sequence[RuleBinding], penalty_bindings: Sequence[PenaltyBinding]
) -> None:
    identifiers = [item.binding_id for item in bindings] + [
        item.binding_id for item in penalty_bindings
    ]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("duplicate binding_id across legal and penalty bindings")


def _validate_pack_item_uniqueness(
    packs: Sequence[_LoadedRiskPack], collection: str, field: str
) -> None:
    values = [
        (str(getattr(item, field)), pack.manifest.pack_id)
        for pack in packs
        for item in getattr(pack, collection)
    ]
    _validate_unique_with_sources(values, field)


def _validate_unique_with_sources(values: Sequence[tuple[str, str]], field: str) -> None:
    seen: dict[str, str] = {}
    for value, source in values:
        if value in seen:
            raise RuleDataError(
                f"Risk Pack 标识冲突：duplicate {field} {value} in {seen[value]} and {source}"
            )
        seen[value] = source


def _validate_unique(items: Sequence[BaseModel], field: str) -> None:
    values = [getattr(item, field) for item in items]
    if len(values) != len(set(values)):
        raise ValueError(f"duplicate {field}")
