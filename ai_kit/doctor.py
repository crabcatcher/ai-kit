"""Проверки готового набора: профиль, шаблоны, документы, реестр и гейты."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, fields as dc_fields
from pathlib import Path
from typing import Any

from ai_kit import baseline, detect, gaps, gates, inputs, interview, precommit, profile, rules, templates
from ai_kit.args import UsageError, ensure_known, normalize
from ai_kit.console import configure_console
from ai_kit.diagnostics import Diagnostic, Report
from ai_kit.paths import KitRootError, kit_root
from ai_kit.toml_io import TomlError, load as load_toml

LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
FEATURE_LINK = re.compile(r"`([^`]+\.md)`")
EMPTY_ADAPTER = re.compile(r"<!-- adapter:([a-z0-9-]+):begin -->\s*<!-- adapter:\1:end -->")
PLACEHOLDER = re.compile(r"(?<![\w/])<[^<>\n]{1,40}>")
FEATURE_SECTIONS = ("## Назначение", "## Логика", "## Контракты", "## Где в коде", "## Нюансы", "## Что не разобрано")
ROLE_SECTIONS = ("## Задача", "## Вход", "## Порядок", "## Выход", "## Чего не делает", "## Деградация")
CODE_PATH = re.compile(r"`([^`]+)`")
EXTERNAL = ("http://", "https://", "mailto:", "tel:")


@dataclass(frozen=True)
class DoctorRequest:
    root: Path
    profile: Path
    adapter: Path | None = None
    kit_root: Path = Path(__file__).resolve().parents[1]
    gates: bool = False
    baseline: str = "baseline.toml"


def run(request: DoctorRequest) -> Report:
    diagnostics: list[Diagnostic] = []
    try:
        documents = templates.load_documents(request.kit_root / "documents.toml", request.kit_root)
    except (OSError, TomlError, templates.TemplateError) as error:
        return Report((Diagnostic("manifest", "error", "documents.toml", str(error)),))

    for error in templates.validate_documents(request.kit_root, documents):
        path, _, message = error.partition(": ")
        diagnostics.append(Diagnostic("template", "error", path, message))

    raw = _load_profile(request, diagnostics)
    adapter = _load_adapter(request, diagnostics)
    patterns, detect_errors = detect.load(adapter or {})
    diagnostics.extend(Diagnostic("adapter", "error", path, message) for path, message in detect_errors)
    if patterns and not detect.matches(request.root, patterns):
        diagnostics.append(
            Diagnostic("adapter", "warning", "detect", "адаптер не узнаёт проект: ни одна маска не найдена")
        )
    if raw is None:
        return Report(tuple(diagnostics))

    try:
        parsed = profile.parse(raw)
    except profile.ProfileError as error:
        diagnostics.extend(
            Diagnostic("profile", "error", path, message) for path, message in error.errors
        )
        return Report(tuple(diagnostics))

    diagnostics.extend(_document_diagnostics(documents, raw, request))
    diagnostics.extend(_role_diagnostics(documents, raw, request, parsed))
    diagnostics.extend(_unknowns_diagnostics(documents, raw, request))
    diagnostics.extend(_features_diagnostics(documents, request, parsed))
    diagnostics.extend(_inputs_diagnostics(parsed, request))
    diagnostics.extend(_stale_diagnostics(adapter, parsed, request))
    adapter_rules, rule_diagnostics = _adapter_rules(adapter)
    diagnostics.extend(rule_diagnostics)
    rules_ok = not rule_diagnostics
    diagnostics.extend(_registry_diagnostics(documents, request, parsed, adapter_rules))
    diagnostics.extend(_baseline_diagnostics(request, _rule_ids(request, adapter_rules, parsed)))
    diagnostics.extend(_precommit_diagnostics(request, parsed))
    diagnostics.extend(_disabled_gaps(parsed))
    diagnostics.extend(_declared_gaps(adapter or {}))

    gate_list, gate_diagnostics = gates.load_gates(adapter or {})
    diagnostics.extend(gate_diagnostics)
    diagnostics.extend(_gate_coverage(gate_list, adapter_rules, rules_ok))
    if gate_list:
        if request.gates:
            baseline_path = _inside(request.root, request.baseline)
            if baseline_path is not None:
                results = gates.run_gates(gate_list, request.root, baseline_path)
                diagnostics.extend(results)
                diagnostics.extend(_stub_registry_diagnostics(results, gate_list, adapter_rules))
        else:
            diagnostics.append(
                Diagnostic("gate", "warning", "gates", "внешние гейты не запускались: нет --gates")
            )
    return Report(tuple(diagnostics))


def _stub_registry_diagnostics(
    results: list[Diagnostic],
    gate_list: list[gates.Gate],
    adapter_rules: list[rules.Rule],
) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    invariants = {gate.id: gate.invariant for gate in gate_list}
    labels = {rule.text: rule.label for rule in adapter_rules}
    for result in results:
        if result.severity != "gap" or "не реализован" not in result.message:
            continue
        label = labels.get(invariants.get(result.path, ""))
        if label in ("гейт", "гейт частичный"):
            diagnostics.append(
                Diagnostic(
                    "registry",
                    "error",
                    result.path,
                    f"гейт {result.path} помечен как «{label}», но заглушка не реализована",
                )
            )
    return diagnostics


def _load_profile(request: DoctorRequest, diagnostics: list[Diagnostic]) -> dict[str, Any] | None:
    try:
        return load_toml(request.profile)
    except (OSError, TomlError) as error:
        diagnostics.append(Diagnostic("profile", "error", request.profile.name, f"профиль не читается: {error}"))
        return None


def _load_adapter(request: DoctorRequest, diagnostics: list[Diagnostic]) -> dict[str, Any] | None:
    if request.adapter is None:
        return None
    try:
        return load_toml(request.adapter)
    except (OSError, TomlError) as error:
        diagnostics.append(Diagnostic("adapter", "error", request.adapter.name, f"адаптер не читается: {error}"))
        return None


def _adapter_rules(adapter: dict[str, Any] | None) -> tuple[list[rules.Rule], list[Diagnostic]]:
    if adapter is None:
        return [], []
    entries = adapter.get("rules", [])
    errors = rules.rule_errors(entries, "A", "rules")
    if errors:
        return [], [Diagnostic("registry", "error", path, message) for path, message in errors]
    return rules.build_rules(entries), []


def _document_diagnostics(
    documents: list[templates.Document],
    values: dict[str, Any],
    request: DoctorRequest,
) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    for document in documents:
        relative = templates.document_path(document, values)
        path = _inside(request.root, relative)
        if path is None:
            diagnostics.append(Diagnostic("document", "error", relative, "путь выходит за каталог проекта"))
            continue
        if not path.is_file():
            diagnostics.append(Diagnostic("document", "error", relative, "документа нет по ожидаемому пути"))
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as error:
            diagnostics.append(Diagnostic("document", "error", relative, f"документ не читается: {error}"))
            continue
        diagnostics.extend(_text_diagnostics(text, relative))
        diagnostics.extend(_link_diagnostics(text, path, relative, request.root))
    return diagnostics


def _role_diagnostics(
    documents: list[templates.Document],
    values: dict[str, Any],
    request: DoctorRequest,
    parsed: profile.Profile,
) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    docs_dir = parsed.docs.dir.replace("\\", "/").strip("/")
    role_prefix = f"{docs_dir}/roles/"
    role_documents: dict[str, str] = {}
    for document in documents:
        relative = templates.document_path(document, values).replace("\\", "/")
        if relative.startswith(role_prefix) and relative.endswith(".md"):
            role_id = relative[len(role_prefix):-3]
            if role_id:
                role_documents[role_id] = relative

    human_roles = list(parsed.process.human_roles)
    review_roles = list(parsed.process.review_roles)

    for role in human_roles:
        if role in role_documents:
            diagnostics.append(
                Diagnostic("role", "error", role_documents[role], f"каноническая роль {role} объявлена человеческой")
            )
            continue
        if role not in review_roles:
            diagnostics.append(
                Diagnostic("role", "warning", f"{role_prefix}{role}.md", f"человеческая роль {role} не объявлена в process.review_roles")
            )

    for role in review_roles:
        if role in human_roles:
            continue
        if role in role_documents:
            relative = role_documents[role]
            path = _inside(request.root, relative)
            if path is None or not path.is_file():
                continue
            text = _read_text(path)
            if text is not None:
                diagnostics.extend(_role_sections(text, relative))
            continue
        relative = f"{role_prefix}{role}.md"
        path = _inside(request.root, relative)
        if path is not None and path.is_file():
            text = _read_text(path)
            if text is None:
                diagnostics.append(Diagnostic("role", "error", relative, "роль не читается"))
                continue
            diagnostics.extend(_text_diagnostics(text, relative))
            diagnostics.extend(_link_diagnostics(text, path, relative, request.root))
            diagnostics.extend(_role_sections(text, relative))
        else:
            diagnostics.append(
                Diagnostic("role", "gap", relative, f"артефакт роли {role} не проверяется: файла нет")
            )

    roles_root = _inside(request.root, role_prefix)
    if roles_root is not None and roles_root.is_dir():
        for path in sorted(roles_root.glob("*.md")):
            role = path.stem
            relative = f"{role_prefix}{path.name}"
            if role in role_documents or role in review_roles:
                continue
            diagnostics.append(
                Diagnostic("role", "warning", relative, f"артефакт роли {role} не объявлен в process.review_roles")
            )
    return diagnostics


def _role_sections(text: str, relative: str) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    lines = text.splitlines()
    headings = {
        line[3:].strip(): index
        for index, line in enumerate(lines)
        if line.startswith("## ") and line[3:].strip()
    }
    for heading in ROLE_SECTIONS:
        title = heading[3:]
        start = headings.get(title)
        if start is None:
            diagnostics.append(Diagnostic("role", "error", relative, f"в роли нет раздела {title}"))
            continue
        end = len(lines)
        for index in range(start + 1, len(lines)):
            if lines[index].startswith("## "):
                end = index
                break
        if _role_body_is_empty(lines[start + 1:end]):
            diagnostics.append(Diagnostic("role", "error", relative, f"раздел {title} пуст"))
    return diagnostics


def _role_body_is_empty(body: list[str]) -> bool:
    content: list[str] = []
    for line in body:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            continue
        content.append(stripped)
    if not content:
        return True
    if len(content) == 2 and "|" in content[0] and _is_table_separator(content[1]):
        return True
    return False


def _is_table_separator(line: str) -> bool:
    cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None


def _unknowns_diagnostics(
    documents: list[templates.Document],
    values: dict[str, Any],
    request: DoctorRequest,
) -> list[Diagnostic]:
    fields: list[str] = []
    for key in ("unknowns", "not_applicable"):
        entries = values.get(key, [])
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("field"), str):
                fields.append(entry["field"])
    if not fields:
        return []
    document = next((item for item in documents if item.id == "architecture"), None)
    if document is None:
        return []
    relative = templates.document_path(document, values)
    path = _inside(request.root, relative)
    if path is None or not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []
    missing = [
        field
        for field in dict.fromkeys(fields)
        if re.search(rf"(?<![\w.\[]){re.escape(field)}(?![\w.\[])", text) is None
    ]
    if not missing:
        return []
    return [
        Diagnostic(
            "document",
            "warning",
            relative,
            "поля профиля не видны в документе: " + ", ".join(missing),
        )
    ]


def _text_diagnostics(text: str, relative: str) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    visible = _visible_text(text)
    if "{{" in visible:
        diagnostics.append(Diagnostic("placeholder", "error", relative, "в результате остались подстановки шаблона"))
    headings = [line for line in text.splitlines() if re.match(r"^#\s+", line)]
    if len(headings) != 1:
        diagnostics.append(
            Diagnostic("document", "error", relative, f"ожидается один заголовок первого уровня, найдено {len(headings)}")
        )
    for error in templates.validate_markers(text):
        diagnostics.append(Diagnostic("marker", "error", relative, error))
    for empty in templates.empty_sections(text):
        diagnostics.append(Diagnostic("section", "warning", relative, f"пустой раздел {empty}"))
    if "/templates/" not in relative:
        for match in EMPTY_ADAPTER.finditer(text):
            diagnostics.append(
                Diagnostic("adapter", "warning", relative, f"фрагмент adapter:{match.group(1)} не заполнен")
            )
        for match in PLACEHOLDER.finditer(_angle_text(text)):
            if "://" in match.group(0):
                continue
            diagnostics.append(
                Diagnostic("placeholder", "warning", relative, f"незаполненная заглушка: {match.group(0)}")
            )
        if "TODO" in visible:
            diagnostics.append(Diagnostic("placeholder", "warning", relative, "в документе остался TODO"))
    return diagnostics


def _visible_text(text: str) -> str:
    visible = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    return re.sub(r"```.*?```", "", visible, flags=re.DOTALL)


def _angle_text(text: str) -> str:
    return re.sub(r"`[^`\n]*`", "", _visible_text(text))


def _link_diagnostics(text: str, path: Path, relative: str, root: Path) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    for match in LINK.finditer(text):
        target = match.group(1)
        if target.startswith(EXTERNAL) or target.startswith("#"):
            continue
        clean = target.split("#", 1)[0]
        if not clean:
            continue
        if clean.startswith("/"):
            diagnostics.append(Diagnostic("link", "error", relative, f"абсолютная ссылка: {target}"))
            continue
        resolved = (path.parent / clean).resolve()
        if _inside(root, resolved.as_posix()) is None:
            diagnostics.append(Diagnostic("link", "error", relative, f"ссылка выходит за проект: {target}"))
            continue
        if not resolved.exists():
            diagnostics.append(Diagnostic("link", "error", relative, f"цель ссылки не найдена: {target}"))
    return diagnostics


def _registry_diagnostics(
    documents: list[templates.Document],
    request: DoctorRequest,
    parsed: profile.Profile,
    adapter_rules: list[rules.Rule],
) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    try:
        canon = rules.load_canon(request.kit_root / "canon" / "registry.md")
    except (OSError, ValueError) as error:
        return [Diagnostic("registry", "error", "canon/registry.md", f"канон не прочитан: {error}")]

    registry_text = _document_text(documents, request, parsed, "registry")
    if registry_text is None:
        if _document_path(documents, request, parsed, "registry") is None:
            diagnostics.append(Diagnostic("registry", "error", "registry", "документа реестра нет"))
    else:
        for row in canon + adapter_rules + parsed.rules:
            if f"| {row.id} |" not in registry_text:
                diagnostics.append(
                    Diagnostic("registry", "error", "registry", f"строка {row.id} не попала в реестр")
                )

    debt_text = _document_text(documents, request, parsed, "tech-debt")
    if parsed.gates and debt_text is not None:
        for gate in parsed.gates:
            if f"| {gate.id} |" not in debt_text:
                diagnostics.append(
                    Diagnostic("registry", "error", "tech-debt", f"гейт {gate.id} не попал в техдолг")
                )
    return diagnostics


def _document_path(
    documents: list[templates.Document],
    request: DoctorRequest,
    parsed: profile.Profile,
    document_id: str,
) -> Path | None:
    document = next((item for item in documents if item.id == document_id), None)
    if document is None:
        return None
    values = {
        "docs": {"dir": parsed.docs.dir},
        "project": {"name": parsed.project.name},
    }
    relative = templates.document_path(document, values)
    path = _inside(request.root, relative)
    if path is None or not path.is_file():
        return None
    return path


def _document_text(
    documents: list[templates.Document],
    request: DoctorRequest,
    parsed: profile.Profile,
    document_id: str,
) -> str | None:
    path = _document_path(documents, request, parsed, document_id)
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None


def _rule_ids(
    request: DoctorRequest,
    adapter_rules: list[rules.Rule],
    parsed: profile.Profile,
) -> set[str]:
    ids = {rule.id for rule in adapter_rules} | {rule.id for rule in parsed.rules}
    try:
        ids.update(rule.id for rule in rules.load_canon(request.kit_root / "canon" / "registry.md"))
    except (OSError, ValueError):
        pass
    return ids


def _baseline_diagnostics(request: DoctorRequest, rule_ids: set[str]) -> list[Diagnostic]:
    path = request.root / request.baseline
    if _inside(request.root, request.baseline) is None:
        return [Diagnostic("baseline", "error", request.baseline, "путь выходит за каталог проекта")]
    if not path.is_file():
        return []
    try:
        data = load_toml(path)
    except (OSError, TomlError) as error:
        return [Diagnostic("baseline", "error", request.baseline, f"baseline не читается: {error}")]
    errors = baseline.violation_errors(data, rule_ids)
    diagnostics = [
        Diagnostic("baseline", "error", f"{request.baseline}:{place}" if place else request.baseline, message)
        for place, message in errors
    ]
    if errors:
        return diagnostics
    for violation in baseline.parse(data, rule_ids):
        if not (request.root / violation.path.split(":", 1)[0]).exists():
            diagnostics.append(
                Diagnostic("baseline", "warning", request.baseline, f"файла из baseline нет: {violation.path}")
            )
    return diagnostics


def _precommit_diagnostics(request: DoctorRequest, parsed: profile.Profile) -> list[Diagnostic]:
    if not parsed.automation.pre_commit:
        return []
    diagnostics: list[Diagnostic] = []
    for relative in (precommit.PRE_COMMIT, precommit.HOOK):
        if not (request.root / relative).is_file():
            diagnostics.append(
                Diagnostic("precommit", "error", relative, "нет артефакта проверки перед коммитом")
            )
    return diagnostics


def _features_diagnostics(
    documents: list[templates.Document],
    request: DoctorRequest,
    parsed: profile.Profile,
) -> list[Diagnostic]:
    folder = _inside(request.root, f"{parsed.docs.dir}/features")
    if folder is None or not folder.is_dir():
        return []
    index_text = _document_text(documents, request, parsed, "features-index")
    diagnostics: list[Diagnostic] = []
    listed: set[str] = set()
    if index_text is not None:
        for line in index_text.splitlines():
            if not line.strip().startswith("|"):
                continue
            for match in FEATURE_LINK.finditer(line):
                relative = match.group(1)
                listed.add(relative)
                target = _inside(request.root, f"{parsed.docs.dir}/{relative}")
                if target is None or not target.is_file():
                    diagnostics.append(
                        Diagnostic("features", "error", "FEATURES.md", f"файла функции нет: {relative}")
                    )
    for path in sorted(folder.glob("*.md")):
        relative = f"features/{path.name}"
        if index_text is not None and relative not in listed:
            diagnostics.append(
                Diagnostic("features", "error", "FEATURES.md", f"функция не внесена в карту: {relative}")
            )
        try:
            content = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as error:
            diagnostics.append(
                Diagnostic("features", "error", relative, f"файл функции не читается: {error}")
            )
            continue
        for section in FEATURE_SECTIONS:
            if section not in content:
                diagnostics.append(
                    Diagnostic("features", "error", relative, f"нет обязательного раздела: {section[3:]}")
                )
                continue
            body = _section_text(content, section)[len(section):].strip()
            if body and set(body) <= set("—-–|: \n\t"):
                diagnostics.append(
                    Diagnostic("placeholder", "warning", relative, f"раздел {section[3:]} заполнен заглушкой")
                )
        for error in templates.validate_markers(content):
            diagnostics.append(Diagnostic("marker", "error", relative, error))
        for empty in templates.empty_sections(content):
            diagnostics.append(Diagnostic("section", "warning", relative, f"пустой раздел {empty}"))
        for match in EMPTY_ADAPTER.finditer(content):
            diagnostics.append(
                Diagnostic("adapter", "warning", relative, f"фрагмент adapter:{match.group(1)} не заполнен")
            )
        for code_path in _code_paths(content):
            target = _inside(request.root, code_path)
            if target is None or not target.exists():
                diagnostics.append(
                    Diagnostic("features", "warning", relative, f"путь кода не найден: {code_path}")
                )
    return diagnostics


def _inputs_diagnostics(parsed: profile.Profile, request: DoctorRequest) -> list[Diagnostic]:
    if not parsed.inputs:
        return []
    folder = _inside(request.root, f"{parsed.docs.dir}/features")
    if folder is None:
        return [
            Diagnostic(
                "inputs",
                "warning",
                "features",
                "каталог функций выходит за каталог проекта: покрытие не проверено",
            )
        ]
    if not folder.is_dir() or not any(folder.glob("*.md")):
        return [
            Diagnostic(
                "inputs",
                "warning",
                "features",
                "файлов функций нет: покрытие входов не проверено",
            )
        ]
    contracts: dict[str, set[str] | None] = {}
    for path in sorted(folder.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        contracts[path.name] = _contract_ids(text)
    if not any(ids is not None for ids in contracts.values()):
        return []
    diagnostics: list[Diagnostic] = []
    if not any(contracts.values()):
        diagnostics.append(
            Diagnostic(
                "inputs",
                "warning",
                "features",
                "раздел «Контракты» есть, но id входов не распознаны: первая колонка должна быть id",
            )
        )
    for entry in parsed.inputs:
        covered = [
            name for name, ids in contracts.items() if ids is not None and entry.id in ids
        ]
        if entry.feature:
            name = entry.feature.split("/", 1)[1]
            if name not in contracts:
                diagnostics.append(
                    Diagnostic(
                        "inputs",
                        "error",
                        f"inputs/{entry.id}",
                        f"файла функции нет: {entry.feature}",
                    )
                )
            elif contracts[name] is None:
                continue
            elif entry.id not in contracts[name]:
                diagnostics.append(
                    Diagnostic(
                        "inputs",
                        "error",
                        f"inputs/{entry.id}",
                        f"вход не указан в «Контрактах» файла {name}",
                    )
                )
            elif len(covered) > 1:
                diagnostics.append(
                    Diagnostic(
                        "inputs",
                        "error",
                        f"inputs/{entry.id}",
                        "вход покрыт в нескольких файлах: " + ", ".join(covered),
                    )
                )
            continue
        if not covered:
            diagnostics.append(
                Diagnostic(
                    "inputs",
                    "error",
                    f"inputs/{entry.id}",
                    "вход не покрыт ни одним файлом функции",
                )
            )
        elif len(covered) > 1:
            diagnostics.append(
                Diagnostic(
                    "inputs",
                    "error",
                    f"inputs/{entry.id}",
                    "вход покрыт в нескольких файлах: " + ", ".join(covered),
                )
            )
    return diagnostics


def _contract_ids(text: str) -> set[str] | None:
    visible = _visible_text(text)
    if "## Контракты" not in visible:
        return None
    section = _section_text(visible, "## Контракты")
    result: set[str] = set()
    for line in section.splitlines():
        if not line.strip().startswith("|") or _is_separator(line):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not cells:
            continue
        value = cells[0].strip().strip("`").strip()
        if inputs.ID.fullmatch(value):
            result.add(value)
    return result


def _section_text(text: str, heading: str) -> str:
    start = text.find(heading)
    if start < 0:
        return ""
    end = text.find("\n## ", start + 1)
    return text[start:] if end < 0 else text[start:end]


def _stale_diagnostics(
    adapter: dict[str, Any] | None,
    parsed: profile.Profile,
    request: DoctorRequest,
) -> list[Diagnostic]:
    if adapter is None:
        return []
    try:
        probes = interview.load_probes(adapter)
    except interview.InterviewError as error:
        return [Diagnostic("adapter", "error", "probes", str(error))]
    if not probes:
        return []
    stack_probes = [probe for probe in probes if probe.field.startswith("stack.")]
    if not stack_probes:
        return []
    hits, misses = interview.run_probes(request.root, stack_probes)
    names_by_field: dict[str, set[str]] = {}
    versions_by_field: dict[str, dict[str, set[str]]] = {}
    for hit in hits:
        if not hit.name:
            continue
        name = hit.name.casefold()
        names_by_field.setdefault(hit.field, set()).add(name)
        if hit.value is not None:
            version = interview.version_value(hit.value)
            if version is not None:
                versions_by_field.setdefault(hit.field, {}).setdefault(name, set()).add(version)
    reasons_by_field: dict[str, list[str]] = {}
    for miss in misses:
        reasons_by_field.setdefault(miss.field, []).append(miss.reason)
    diagnostics: list[Diagnostic] = []
    for field in sorted({probe.field for probe in stack_probes}):
        entries = _stack_entries(parsed, field)
        if not entries:
            continue
        confirmed = names_by_field.get(field, set())
        stale_names = [
            name for name in _unique_names(entries) if name.casefold() not in confirmed
        ]
        if confirmed:
            if stale_names:
                diagnostics.append(
                    Diagnostic(
                        "stale",
                        "warning",
                        field,
                        "проба не подтвердила: " + ", ".join(sorted(stale_names)),
                    )
                )
            stale_versions = _stale_versions(entries, field, confirmed, versions_by_field)
            if stale_versions:
                diagnostics.append(
                    Diagnostic(
                        "stale",
                        "warning",
                        field,
                        "проба не подтвердила версию: " + ", ".join(stale_versions),
                    )
                )
        elif reasons_by_field.get(field):
            diagnostics.append(
                Diagnostic(
                    "stale",
                    "warning",
                    field,
                    "проба не нашла значение; старые факты поля не подтверждены: "
                    + ", ".join(sorted(_unique_names(entries))),
                )
            )
    return diagnostics


def _unique_names(entries: list[tuple[str, str | None]]) -> list[str]:
    names: dict[str, str] = {}
    for name, _ in entries:
        names.setdefault(name.casefold(), name)
    return list(names.values())


def _stack_entries(parsed: profile.Profile, field: str) -> list[tuple[str, str | None]]:
    if not field.startswith("stack."):
        return []
    key = field.split(".", 1)[1]
    stack_fields = {item.name for item in dc_fields(profile.Stack)}
    if key not in stack_fields:
        return []
    items = getattr(parsed.stack, key)
    if not isinstance(items, list):
        return []
    return [
        (item.name, item.version)
        for item in items
        if item.provenance == "probe" and item.evidence
    ]


def _stale_versions(
    entries: list[tuple[str, str | None]],
    field: str,
    confirmed: set[str],
    versions_by_field: dict[str, dict[str, set[str]]],
) -> list[str]:
    result: list[str] = []
    seen: set[tuple[str, str | None]] = set()
    for name, version in entries:
        key = name.casefold()
        if version is None or key not in confirmed or (key, version) in seen:
            continue
        seen.add((key, version))
        found = sorted(versions_by_field.get(field, {}).get(key, set()))
        if not found or version in found:
            continue
        result.append(f"{name} (в профиле {version}, найдено {', '.join(found)})")
    return result


def _code_paths(text: str) -> list[str]:
    start = text.find("## Где в коде")
    if start < 0:
        return []
    end = text.find("\n## ", start + 1)
    section = text[start:] if end < 0 else text[start:end]
    paths: list[str] = []
    for line in section.splitlines():
        stripped = line.strip()
        if stripped.startswith("|"):
            if _is_separator(stripped):
                continue
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if len(cells) < 2:
                continue
            for match in CODE_PATH.finditer(cells[-1]):
                value = _code_value(match.group(1))
                if value:
                    paths.append(value)
            continue
        if stripped.startswith(("-", "*")):
            for match in CODE_PATH.finditer(stripped):
                value = _code_value(match.group(1))
                if value and ("/" in value or "\\" in value):
                    paths.append(value)
    return paths


def _code_value(raw: str) -> str | None:
    value = re.sub(r":\d+(?:-\d+)?$", "", raw.strip())
    if not value or value == "—" or value.startswith(("http", "#", "<")) or "*" in value:
        return None
    return value


def _is_separator(line: str) -> bool:
    cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells)


def _disabled_gaps(parsed: profile.Profile) -> list[Diagnostic]:
    return [
        Diagnostic("gate", "gap", gate.id, f"гейт отключён: {gate.reason}")
        for gate in parsed.gates
    ]


def _declared_gaps(adapter: dict[str, Any]) -> list[Diagnostic]:
    entries = adapter.get("gaps", [])
    problems = gaps.errors(entries)
    if problems:
        return [Diagnostic("adapter", "error", path, message) for path, message in problems]
    return [
        Diagnostic("gate", "gap", gap.id, f"заявленный пробел: {gap.reason}")
        for gap in gaps.load(entries)
    ]


def _gate_coverage(
    gate_list: list[gates.Gate],
    adapter_rules: list[rules.Rule],
    rules_ok: bool,
) -> list[Diagnostic]:
    if not rules_ok:
        return []
    diagnostics: list[Diagnostic] = []
    texts = {rule.text for rule in adapter_rules}
    for gate in gate_list:
        if gate.invariant not in texts:
            diagnostics.append(
                Diagnostic(
                    "registry",
                    "error",
                    gate.id,
                    f"у гейта {gate.id} нет строки реестра с инвариантом «{gate.invariant}»",
                )
            )
    gate_texts = {gate.invariant for gate in gate_list}
    for rule in adapter_rules:
        if rule.label in ("гейт", "гейт частичный") and rule.text not in gate_texts:
            diagnostics.append(
                Diagnostic(
                    "registry",
                    "error",
                    rule.id,
                    f"правило {rule.id} помечено «{rule.label}», но гейта нет",
                )
            )
    return diagnostics


def _inside(root: Path, relative: str) -> Path | None:
    base = root.resolve()
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    return candidate


def _option(args: list[str], name: str) -> str | None:
    if name not in args:
        return None
    index = args.index(name)
    return args[index + 1] if index + 1 < len(args) else ""


def main(argv: list[str] | None = None) -> int:
    configure_console()
    args = normalize(sys.argv[1:] if argv is None else argv)
    try:
        ensure_known(
            args,
            {"--profile", "--adapter", "--gates", "--json", "--baseline", "--help"},
            {"--profile", "--adapter", "--baseline"},
        )
    except UsageError as error:
        print(f"{error}\nИспользование: python -m ai_kit.doctor --help", file=sys.stderr)
        return 2
    if "--help" in args:
        print(__doc__)
        return 0

    profile_path = _option(args, "--profile")
    adapter_path = _option(args, "--adapter")
    if profile_path is None or profile_path == "" or adapter_path == "":
        print(
            "Использование: python -m ai_kit.doctor --profile <путь> [--adapter <путь>] [--gates] [--baseline <путь>] [--json]",
            file=sys.stderr,
        )
        return 2

    try:
        root = kit_root()
    except KitRootError as error:
        print(error, file=sys.stderr)
        return 2

    request = DoctorRequest(
        root=Path.cwd(),
        profile=Path(profile_path),
        adapter=Path(adapter_path) if adapter_path else None,
        kit_root=root,
        gates="--gates" in args,
        baseline=_option(args, "--baseline") or "baseline.toml",
    )
    report = run(request)
    if "--json" in args:
        print(report.to_json())
    else:
        print(report.to_table())
        print(report.summary())
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
