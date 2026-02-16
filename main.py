"""
Фильтрация объектов телеком-сети по параметрам.

Есть объекты (ENODEB, NODE, CELL) с параметрами (POWER, BAND, TX_MODE, ...).
Скрипт загружает их из CSV, применяет набор фильтров из JSON
и для каждого фильтра считает, сколько объектов ему соответствуют.

Значения параметров могут быть составными: "3549/9745/6499" — это набор
элементов, разделённых "/". Операции "in" и "not in" работают именно
с такими наборами (проверяют вхождение/отсутствие элементов).
"""

import csv
import json
import time
from pathlib import Path
from collections import defaultdict

# Разделитель элементов в составных значениях параметров (например "800/1800/2600")
SEP = "/"

BASE_DIR = Path(__file__).parent


# ── Загрузка данных ────────────────────────────────────────────


def read_objects(path):
    """Читает objects.csv → словарь {тип_объекта: множество его id}."""
    ids_by_type = defaultdict(set)
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            ids_by_type[row["object_type"]].add(int(row["object_id"]))
    return dict(ids_by_type)


def read_params(path):
    """Читает params.csv → словарь {id_объекта: {имя_параметра: значение}}."""
    params = defaultdict(dict)
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            params[int(row["object_id"])][row["prm_type"]] = row["value"]
    return dict(params)


def read_filters(path):
    """Читает filters.json. Поддерживает и [{...}] и {"filters": [{...}]}."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data["filters"] if isinstance(data, dict) and "filters" in data else data


# ── Индексы для быстрого поиска ────────────────────────────────
#
# Без индексов для каждого фильтра пришлось бы перебирать все объекты.
# Индексы позволяют для операций "=" и "!=" сразу получить нужное
# множество id, без полного перебора.


def build_indexes(ids_by_type, params):
    """
    Строит два индекса:

    by_value:   тип → параметр → значение → {id объектов с таким значением}
                Позволяет за O(1) найти все ENODEB с BAND=800.

    with_param: тип → параметр → {id объектов, у которых этот параметр вообще есть}
                Нужен для "!=" — сначала берём всех, у кого параметр есть,
                потом вычитаем тех, у кого точное совпадение.
    """
    by_value = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    with_param = defaultdict(lambda: defaultdict(set))

    # Обратный маппинг id → тип, чтобы при обходе params знать тип объекта
    id_to_type = {}
    for obj_type, ids in ids_by_type.items():
        for oid in ids:
            id_to_type[oid] = obj_type

    for oid, obj_params in params.items():
        obj_type = id_to_type.get(oid)
        if obj_type is None:
            continue
        for param, value in obj_params.items():
            by_value[obj_type][param][value].add(oid)
            with_param[obj_type][param].add(oid)

    return by_value, with_param


# ── Матчинг по условиям ───────────────────────────────────────


def split(value):
    """Разбивает составное значение "a/b/c" в множество {"a", "b", "c"}."""
    return set(value.split(SEP))


def match_equal(by_value, obj_type, param, value):
    """
    Операция "=": точное совпадение значения параметра.

    Для простых значений (BAND=800) — прямой lookup по индексу.
    Для составных (ARRAY_PARAM=3549/9745) — сравнение как множеств,
    потому что порядок элементов не важен: "a/b" == "b/a".
    """
    if SEP not in value:
        return by_value.get(obj_type, {}).get(param, {}).get(value, set())

    # Составное значение — перебираем все варианты в индексе
    # и сравниваем как множества, игнорируя порядок
    target = frozenset(value.split(SEP))
    matched = set()
    for stored, oids in by_value.get(obj_type, {}).get(param, {}).items():
        if SEP in stored and frozenset(stored.split(SEP)) == target:
            matched |= oids
    return matched


def match_not_equal(by_value, with_param, obj_type, param, value):
    """
    Операция "!=": параметр существует, но значение отличается.

    Объекты без этого параметра вообще не попадают в результат —
    "!=" подразумевает, что параметр должен быть.
    """
    has = with_param.get(obj_type, {}).get(param, set())
    exact = by_value.get(obj_type, {}).get(param, {}).get(value, set())
    return has - exact


def match_contains(params, candidates, param, value, negate=False):
    """
    Операции "in" / "not in" для составных значений.

    "in":     фильтр="800/1800", объект="800/1800/2600" → да (800 и 1800 есть в объекте)
    "not in": фильтр="800",      объект="1800/2600"     → да (800 нет в объекте)

    Здесь нельзя использовать индекс — нужно проверять каждого кандидата,
    потому что мы сравниваем подмножества, а не точные значения.
    """
    target = split(value)
    result = set()
    for oid in candidates:
        actual = params.get(oid, {}).get(param)
        if actual is None:
            continue
        actual_parts = split(actual)
        if negate:
            if target.isdisjoint(actual_parts):
                result.add(oid)
        else:
            if target.issubset(actual_parts):
                result.add(oid)
    return result


# ── Применение фильтра ────────────────────────────────────────


def apply_filter(filt, ids_by_type, params, by_value, with_param):
    """
    Применяет один фильтр и возвращает количество подходящих объектов.

    Условия внутри фильтра объединяются через AND — объект должен
    соответствовать всем условиям одновременно. Поэтому после каждого
    условия множество кандидатов только сужается (пересечение).
    """
    obj_type = filt["object_type"]
    conditions = filt.get("conditions", {})
    all_ids = ids_by_type.get(obj_type, set())

    # Нет условий — подходят все объекты этого типа
    if not conditions:
        return len(all_ids)

    candidates = None

    for param, cond in conditions.items():
        op, value = cond["op"], cond["value"]

        if op == "=":
            matched = match_equal(by_value, obj_type, param, value)
        elif op == "!=":
            matched = match_not_equal(by_value, with_param, obj_type, param, value)
        elif op in ("in", "not in"):
            # "in"/"not in" не могут использовать индекс — перебираем кандидатов
            if candidates is None:
                candidates = all_ids.copy()
            candidates = match_contains(params, candidates, param, value, negate=(op == "not in"))
            if not candidates:
                return 0
            continue
        else:
            raise ValueError(f"Неизвестная операция: {op}")

        # Пересекаем с предыдущими кандидатами (AND-логика)
        candidates = matched if candidates is None else candidates & matched
        if not candidates:
            return 0

    if candidates is None:
        return len(all_ids)

    # Финальная проверка: кандидаты должны принадлежать нужному типу
    return len(candidates & all_ids)


# ── Точка входа ────────────────────────────────────────────────


def main():
    t0 = time.time()

    print("Загрузка данных...")
    ids_by_type = read_objects(BASE_DIR / "objects.csv")
    params = read_params(BASE_DIR / "params.csv")

    total = sum(len(ids) for ids in ids_by_type.values())
    print(f"  Объектов: {total:,}")
    print(f"  С параметрами: {len(params):,}")
    for obj_type, ids in ids_by_type.items():
        print(f"    {obj_type}: {len(ids):,}")

    print("Построение индексов...")
    by_value, with_param = build_indexes(ids_by_type, params)

    filters = read_filters(BASE_DIR / "filters.json")
    print(f"  Фильтров: {len(filters)}")

    t1 = time.time()
    print(f"Загрузка и индексация: {t1 - t0:.2f}с\n")

    print("Применение фильтров...")
    results = [
        {"filter_id": f["filter_id"], "count": apply_filter(f, ids_by_type, params, by_value, with_param)}
        for f in filters
    ]

    t2 = time.time()
    print(f"Фильтрация: {t2 - t1:.2f}с\n")

    output = {
        "filters_count": len(filters),
        "elapsed_time_sec": round(t2 - t0, 3),
        "results": results,
    }
    print(json.dumps(output, indent=2, ensure_ascii=False))

    output_path = BASE_DIR / "result.json"
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
    print(f"\nРезультат сохранён в {output_path}")


if __name__ == "__main__":
    main()
