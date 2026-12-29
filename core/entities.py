"""Сущности Version 2 (этап 4.4): люди и компании, упоминания и граф связей.

Миграция v11:
- entities (name, name_key — стем, kind person/company);
- entity_links (упоминание сущности в задаче task или знании knowledge).

sync_from_index пересобирает упоминания из task_index и knowledge_items (без архивных
знаний). Граф связей (build_graph): узлы — сущности, задачи и знания; рёбра —
упоминания, типизированные связи знаний, источник знания → задача и со-упоминание
сущностей в одном объекте.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core import knowledge, storage, textnorm

logger = logging.getLogger(__name__)

KIND_PERSON = "person"
KIND_COMPANY = "company"
ALL_KINDS = (KIND_PERSON, KIND_COMPANY)
KIND_LABELS_RU = {KIND_PERSON: "Человек", KIND_COMPANY: "Компания"}
_KIND_SYNONYMS = {
    "person": KIND_PERSON, "человек": KIND_PERSON, "люди": KIND_PERSON,
    "контакт": KIND_PERSON, "имя": KIND_PERSON,
    "company": KIND_COMPANY, "компания": KIND_COMPANY, "организация": KIND_COMPANY,
    "фирма": KIND_COMPANY, "юрлицо": KIND_COMPANY,
}

_ENTITY_RE = re.compile(r"\b[А-ЯЁA-Z][а-яёa-z0-9-]{2,}\b")
_STOP_WORDS = (
    "это", "этот", "эта", "эти", "если", "когда", "такой", "такие", "также", "тоже",
    "после", "перед", "через", "среди", "около", "вокруг", "между", "который", "которые",
    "нужно", "можно", "важно", "например", "итого", "итак", "только", "будет", "были",
    "быть", "надо", "затем", "зачем", "для", "что", "как", "где", "или", "при", "под",
    "над", "без", "про", "его", "она", "они", "оно", "все", "всё", "ещё", "еще", "уже",
    "кратко", "главное", "итог", "вывод", "суть",
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
)
_STOP_STEMS = frozenset(textnorm.stem(word) for word in _STOP_WORDS)
_COMPANY_MARKERS = frozenset({
    "ооо", "оао", "зао", "пао", "ао", "ип", "компания", "компании", "компанию",
    "фирма", "фирмы", "фирму", "организация", "организации", "банк", "завод",
    "магазин", "поставщик", "поставщика", "клиент", "клиента", "партнёр", "партнер",
    "подрядчик", "агентство", "студия", "сервис", "llc", "inc", "ltd", "gmbh", "corp",
})
_EMPTY_SENTENCE_CHARS = ".!?…:\n"


@dataclass(frozen=True)
class Entity:
    id: str
    name: str
    name_key: str
    kind: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class EntityMention:
    target_type: str  # 'task' | 'knowledge'
    target_id: str
    title: str
    url: str | None = None


@dataclass(frozen=True)
class GraphNode:
    id: str
    kind: str  # 'person' | 'company' | 'task' | 'knowledge'
    label: str


@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    relation: str


@dataclass(frozen=True)
class Graph:
    nodes: tuple[GraphNode, ...] = ()
    edges: tuple[GraphEdge, ...] = ()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_name(value: Any) -> str:
    return " ".join(str(value or "").split())


def _entity_key(name: str) -> str:
    text = normalize_name(name)
    if not text:
        return ""
    return textnorm.stem(text) or text.casefold()


def normalize_kind(value: Any) -> str:
    text = normalize_name(value).casefold()
    return _KIND_SYNONYMS.get(text, KIND_PERSON)


def _display_priority(name: str) -> int:
    """Насколько форма имени похожа на именительный падеж (для выбора отображаемого имени)."""
    text = normalize_name(name)
    if not text:
        return -1
    last = text.casefold()[-1]
    if last in "йбвгджзклмнпрстфхцчшщ":
        return 3
    if last in "ая":
        return 2
    if last == "ь":
        return 1
    return 0


def _is_sentence_start(text: str, start: int) -> bool:
    index = start - 1
    while index >= 0 and text[index] in " \t\"«»'([":
        index -= 1
    if index < 0:
        return True
    return text[index] in _EMPTY_SENTENCE_CHARS


def _detect_kind(source: str, match: re.Match) -> str:
    word = match.group(0)
    if word.casefold().endswith(("банк", "банком", "банка")):
        return KIND_COMPANY
    prefix = source[: match.start()].rstrip(" \t\n\r«»\"'(—–-:.,;")
    if prefix:
        prev = re.search(r"([A-Za-zА-Яа-яЁё0-9]+)$", prefix)
        if prev and prev.group(1).casefold() in _COMPANY_MARKERS:
            return KIND_COMPANY
    return KIND_PERSON


def extract_entities(text: str) -> list[tuple[str, str]]:
    """Извлекает [(имя, kind)] из текста: имена собственные, компании — по контексту."""
    source = str(text or "")
    results: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in _ENTITY_RE.finditer(source):
        if _is_sentence_start(source, match.start()):
            continue
        word = normalize_name(match.group(0))
        stemmed = textnorm.stem(word)
        if not stemmed or stemmed in _STOP_STEMS:
            continue
        kind = _detect_kind(source, match)
        key = (stemmed, kind)
        if key in seen:
            continue
        seen.add(key)
        results.append((word, kind))
    return results


def _row_to_entity(row: sqlite3.Row) -> Entity:
    return Entity(
        id=row["id"],
        name=row["name"],
        name_key=row["name_key"],
        kind=row["kind"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# --- CRUD сущностей ---

def ensure_entity(
    name: str,
    kind: str = KIND_PERSON,
    *,
    db_path: str | Path | None = None,
) -> Entity:
    """Возвращает сущность по имени и типу, создавая её при отсутствии."""
    clean_name = normalize_name(name)
    if not clean_name:
        raise ValueError("Имя сущности не может быть пустым.")
    canonical_kind = normalize_kind(kind)
    key = _entity_key(clean_name)
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM entities WHERE name_key = ? AND kind = ?",
            (key, canonical_kind),
        ).fetchone()
        if row is not None:
            existing = _row_to_entity(row)
            if _display_priority(clean_name) > _display_priority(existing.name):
                now = _utc_now_iso()
                conn.execute(
                    "UPDATE entities SET name = ?, updated_at = ? WHERE id = ?",
                    (clean_name, now, existing.id),
                )
                return Entity(
                    id=existing.id,
                    name=clean_name,
                    name_key=existing.name_key,
                    kind=existing.kind,
                    created_at=existing.created_at,
                    updated_at=now,
                )
            return existing
        entity_id = uuid.uuid4().hex
        now = _utc_now_iso()
        conn.execute(
            "INSERT INTO entities (id, name, name_key, kind, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (entity_id, clean_name, key, canonical_kind, now, now),
        )
    logger.info("Сущности: добавлена «%s» (%s)", clean_name, canonical_kind)
    return Entity(
        id=entity_id,
        name=clean_name,
        name_key=key,
        kind=canonical_kind,
        created_at=now,
        updated_at=now,
    )


def get_entity(
    name_or_id: str,
    *,
    kind: str | None = None,
    db_path: str | Path | None = None,
) -> Entity | None:
    value = str(name_or_id or "").strip()
    if not value:
        return None
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute("SELECT * FROM entities WHERE id = ?", (value,)).fetchone()
        if row is None:
            key = _entity_key(value)
            if kind is not None:
                row = conn.execute(
                    "SELECT * FROM entities WHERE name_key = ? AND kind = ?",
                    (key, normalize_kind(kind)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM entities WHERE name_key = ? "
                    "ORDER BY CASE kind WHEN 'person' THEN 0 ELSE 1 END LIMIT 1",
                    (key,),
                ).fetchone()
    return _row_to_entity(row) if row else None


def list_entities(
    *, kind: str | None = None, db_path: str | Path | None = None
) -> list[Entity]:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        if kind is not None and str(kind).strip():
            rows = conn.execute(
                "SELECT * FROM entities WHERE kind = ?", (normalize_kind(kind),)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM entities").fetchall()
    entities = [_row_to_entity(row) for row in rows]
    entities.sort(
        key=lambda entity: (
            0 if entity.kind == KIND_PERSON else 1,
            entity.name.casefold(),
        )
    )
    return entities


def delete_entity(entity_id: str, *, db_path: str | Path | None = None) -> bool:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute("DELETE FROM entity_links WHERE entity_id = ?", (entity_id,))
        cursor = conn.execute("DELETE FROM entities WHERE id = ?", (entity_id,))
        return cursor.rowcount > 0


# --- синхронизация упоминаний ---

def sync_from_index(*, db_path: str | Path | None = None) -> int:
    """Пересобирает упоминания из задач и знаний. Возвращает число упоминаний."""
    storage.ensure_db(db_path)
    now = _utc_now_iso()
    with storage.connect(db_path) as conn:
        task_rows = conn.execute("SELECT page_id, title FROM task_index").fetchall()
        knowledge_rows = conn.execute(
            "SELECT page_id, title, body FROM knowledge_items WHERE status <> ?",
            (knowledge.STATUS_ARCHIVED,),
        ).fetchall()
        existing = {
            (row["name_key"], row["kind"]): _row_to_entity(row)
            for row in conn.execute("SELECT * FROM entities").fetchall()
        }

        def ensure(name: str, kind: str) -> Entity | None:
            clean_name = normalize_name(name)
            key = _entity_key(clean_name)
            if not key:
                return None
            entry = existing.get((key, kind))
            if entry is not None:
                if _display_priority(clean_name) > _display_priority(entry.name):
                    conn.execute(
                        "UPDATE entities SET name = ?, updated_at = ? WHERE id = ?",
                        (clean_name, now, entry.id),
                    )
                    entry = Entity(
                        id=entry.id,
                        name=clean_name,
                        name_key=entry.name_key,
                        kind=entry.kind,
                        created_at=entry.created_at,
                        updated_at=now,
                    )
                    existing[(key, kind)] = entry
                return entry
            entity_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO entities (id, name, name_key, kind, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (entity_id, clean_name, key, kind, now, now),
            )
            entry = Entity(entity_id, clean_name, key, kind, now, now)
            existing[(key, kind)] = entry
            return entry

        links: list[tuple[str, str, str]] = []
        for row in task_rows:
            for name, kind in extract_entities(row["title"] or ""):
                entity = ensure(name, kind)
                if entity is not None:
                    links.append((entity.id, "task", row["page_id"]))
        for row in knowledge_rows:
            text = f"{row['title'] or ''}\n{row['body'] or ''}"
            for name, kind in extract_entities(text):
                entity = ensure(name, kind)
                if entity is not None:
                    links.append((entity.id, "knowledge", row["page_id"]))

        unique_links = list(dict.fromkeys(links))
        conn.execute("DELETE FROM entity_links")
        for entity_id, target_type, target_id in unique_links:
            conn.execute(
                "INSERT OR IGNORE INTO entity_links "
                "(entity_id, target_type, target_id, created_at) VALUES (?, ?, ?, ?)",
                (entity_id, target_type, target_id, now),
            )
    logger.info(
        "Сущности: %d сущностей, %d упоминаний", len(existing), len(unique_links)
    )
    return len(unique_links)


def mention_counts(*, db_path: str | Path | None = None) -> dict[str, int]:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT entity_id, COUNT(*) AS n FROM entity_links GROUP BY entity_id"
        ).fetchall()
    return {row["entity_id"]: int(row["n"]) for row in rows}


def mentions_for_entity(
    name_or_id: str, *, db_path: str | Path | None = None
) -> list[EntityMention]:
    entity = get_entity(name_or_id, db_path=db_path)
    if entity is None:
        return []
    storage.ensure_db(db_path)
    mentions: list[EntityMention] = []
    with storage.connect(db_path) as conn:
        links = conn.execute(
            "SELECT target_type, target_id FROM entity_links WHERE entity_id = ?",
            (entity.id,),
        ).fetchall()
        for link in links:
            if link["target_type"] == "task":
                row = conn.execute(
                    "SELECT title, url FROM task_index WHERE page_id = ?",
                    (link["target_id"],),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT title, url FROM knowledge_items WHERE page_id = ?",
                    (link["target_id"],),
                ).fetchone()
            title = (row["title"] if row and row["title"] else "(удалено)") or "(удалено)"
            url = row["url"] if row else None
            mentions.append(
                EntityMention(
                    target_type=link["target_type"],
                    target_id=link["target_id"],
                    title=title,
                    url=url,
                )
            )
    mentions.sort(key=lambda mention: (mention.target_type, mention.title.casefold()))
    return mentions


def entities_for_target(
    target_type: str, target_id: str, *, db_path: str | Path | None = None
) -> list[Entity]:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT e.* FROM entity_links l JOIN entities e ON e.id = l.entity_id "
            "WHERE l.target_type = ? AND l.target_id = ?",
            (target_type, target_id),
        ).fetchall()
    entities = [_row_to_entity(row) for row in rows]
    entities.sort(key=lambda entity: (entity.kind, entity.name.casefold()))
    return entities


def co_mentioned(
    entity_id: str, *, db_path: str | Path | None = None
) -> list[tuple[Entity, int]]:
    """Сущности, упомянутые в тех же задачах/знаниях, и число общих объектов."""
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT l2.entity_id AS other_id, COUNT(*) AS shared "
            "FROM entity_links l1 JOIN entity_links l2 "
            "ON l1.target_type = l2.target_type AND l1.target_id = l2.target_id "
            "WHERE l1.entity_id = ? AND l2.entity_id <> l1.entity_id "
            "GROUP BY l2.entity_id",
            (entity_id,),
        ).fetchall()
        result: list[tuple[Entity, int]] = []
        for row in rows:
            other_row = conn.execute(
                "SELECT * FROM entities WHERE id = ?", (row["other_id"],)
            ).fetchone()
            if other_row is not None:
                result.append((_row_to_entity(other_row), int(row["shared"])))
    result.sort(key=lambda pair: (-pair[1], pair[0].name.casefold()))
    return result


# --- граф связей ---

def build_graph(*, db_path: str | Path | None = None) -> Graph:
    """Граф: сущности, задачи, знания и рёбра (упоминания/связи/источники/со-упоминания)."""
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        entity_rows = conn.execute("SELECT * FROM entities ORDER BY kind, name").fetchall()
        task_rows = conn.execute("SELECT page_id, title FROM task_index").fetchall()
        knowledge_rows = conn.execute(
            "SELECT page_id, title FROM knowledge_items WHERE status <> ?",
            (knowledge.STATUS_ARCHIVED,),
        ).fetchall()
        link_rows = conn.execute(
            "SELECT entity_id, target_type, target_id FROM entity_links"
        ).fetchall()

    entities = {row["id"]: _row_to_entity(row) for row in entity_rows}
    tasks = {row["page_id"]: row["title"] for row in task_rows}
    knowledge_titles = {row["page_id"]: row["title"] for row in knowledge_rows}

    nodes: dict[str, GraphNode] = {}
    edges: list[GraphEdge] = []
    seen_edges: set[tuple[str, str, str]] = set()

    def add_node(node_id: str, kind: str, label: str) -> None:
        if node_id not in nodes:
            nodes[node_id] = GraphNode(id=node_id, kind=kind, label=label)

    def add_edge(source: str, target: str, relation: str) -> None:
        if source == target:
            return
        key = (source, target, relation)
        if key in seen_edges:
            return
        seen_edges.add(key)
        edges.append(GraphEdge(source=source, target=target, relation=relation))

    for entity in entities.values():
        add_node(f"entity:{entity.id}", entity.kind, entity.name)
    for page_id, title in tasks.items():
        add_node(f"task:{page_id}", "task", title or "Без названия")
    for page_id, title in knowledge_titles.items():
        add_node(f"knowledge:{page_id}", "knowledge", title or "Без названия")

    co_targets: dict[str, set[str]] = defaultdict(set)
    for row in link_rows:
        entity = entities.get(row["entity_id"])
        if entity is None:
            continue
        entity_node = f"entity:{entity.id}"
        if row["target_type"] == "task":
            if row["target_id"] not in tasks:
                continue
            target_node = f"task:{row['target_id']}"
            add_node(target_node, "task", tasks[row["target_id"]] or "Без названия")
        else:
            if row["target_id"] not in knowledge_titles:
                continue
            target_node = f"knowledge:{row['target_id']}"
            add_node(
                target_node, "knowledge", knowledge_titles[row["target_id"]] or "Без названия"
            )
        add_edge(entity_node, target_node, "mentions")
        co_targets[target_node].add(entity_node)

    for entity_nodes in co_targets.values():
        ordered = sorted(entity_nodes)
        for index, first in enumerate(ordered):
            for second in ordered[index + 1:]:
                add_edge(first, second, "co_mentioned")

    for relation in knowledge.list_relations(db_path=db_path):
        source_node = f"knowledge:{relation.source_page_id}"
        target_node = f"knowledge:{relation.target_page_id}"
        if source_node not in nodes or target_node not in nodes:
            continue
        add_edge(source_node, target_node, relation.relation_type)

    for item in knowledge.list_items(limit=100000, db_path=db_path):
        if item.status == knowledge.STATUS_ARCHIVED:
            continue
        source_node = f"knowledge:{item.page_id}"
        if source_node not in nodes:
            continue
        for source_id in item.sources:
            if source_id not in tasks:
                continue
            target_node = f"task:{source_id}"
            add_node(target_node, "task", tasks[source_id] or "Без названия")
            add_edge(source_node, target_node, "source")

    return Graph(nodes=tuple(nodes.values()), edges=tuple(edges))


# --- форматирование ---

def format_entities_list(
    entities: list[Entity], counts: dict[str, int] | None = None
) -> str:
    counts = counts or {}
    if not entities:
        return "👥 Сущностей пока нет. Они появятся автоматически из задач и знаний."
    people = [entity for entity in entities if entity.kind == KIND_PERSON]
    companies = [entity for entity in entities if entity.kind == KIND_COMPANY]
    lines = [f"👥 Сущности ({len(entities)}):"]
    if people:
        lines.append(
            "👤 Люди: "
            + ", ".join(f"{entity.name} ({counts.get(entity.id, 0)})" for entity in people)
        )
    if companies:
        lines.append(
            "🏢 Компании: "
            + ", ".join(
                f"{entity.name} ({counts.get(entity.id, 0)})" for entity in companies
            )
        )
    lines.append("\nКарточка: /entity <имя>")
    return "\n".join(lines)


def format_entity_card(
    entity: Entity,
    mentions: list[EntityMention],
    co: list[tuple[Entity, int]] | None = None,
) -> str:
    icon = "🏢" if entity.kind == KIND_COMPANY else "👤"
    label = KIND_LABELS_RU.get(entity.kind, entity.kind)
    lines = [f"{icon} {entity.name} ({label})", f"Упоминаний: {len(mentions)}"]
    task_mentions = [m for m in mentions if m.target_type == "task"]
    knowledge_mentions = [m for m in mentions if m.target_type == "knowledge"]
    if task_mentions:
        lines.append("\n📅 Задачи:")
        for mention in task_mentions[:10]:
            lines.append(f"• {mention.title}")
    if knowledge_mentions:
        lines.append("\n📚 Знания:")
        for mention in knowledge_mentions[:10]:
            lines.append(f"• {mention.title}")
    if not mentions:
        lines.append("Упоминаний пока нет.")
    if co:
        lines.append("\n🔗 Рядом упоминаются:")
        for other, shared in co[:10]:
            lines.append(f"• {other.name} ({shared})")
    return "\n".join(lines)


def format_graph_summary(graph: Graph) -> str:
    if not graph.nodes:
        return "🕸 Граф связей пуст: пока нет сущностей, задач и знаний."
    counts = {"person": 0, "company": 0, "task": 0, "knowledge": 0}
    for node in graph.nodes:
        counts[node.kind] = counts.get(node.kind, 0) + 1
    degree: dict[str, int] = {}
    for edge in graph.edges:
        degree[edge.source] = degree.get(edge.source, 0) + 1
        degree[edge.target] = degree.get(edge.target, 0) + 1
    lines = [
        f"🕸 Граф связей: узлов {len(graph.nodes)}, рёбер {len(graph.edges)}",
        f"👤 Люди: {counts['person']} · 🏢 Компании: {counts['company']} · "
        f"📅 Задачи: {counts['task']} · 📚 Знания: {counts['knowledge']}",
    ]
    entity_nodes = [
        node for node in graph.nodes if node.kind in (KIND_PERSON, KIND_COMPANY)
    ]
    entity_nodes.sort(key=lambda node: (-degree.get(node.id, 0), node.label.casefold()))
    if entity_nodes:
        lines.append("\nТоп сущностей по числу связей:")
        for node in entity_nodes[:5]:
            icon = "🏢" if node.kind == KIND_COMPANY else "👤"
            lines.append(f"• {icon} {node.label} — {degree.get(node.id, 0)}")
    return "\n".join(lines)
