# Данные контейнерных (запасных) прогонов фазы 1

`lp_container_runs.tgz` — копия журналов запасных прогонов из контейнера Claude. Без этой копии они
пропадут вместе с контейнером. Финальная версия: прогоны остановились 17 ноября около 17:39 UTC
на 30.3 ч (lp1) и 30.7 ч (lp_shadow).

- `lp1/` — 5 рынков утреннего отбора: `paper.jsonl` (журнал `polybot/lp.py`), `markets.json`, `select.log`
- `lp_shadow/` — 30 рынков, только для распределения markout
- `health.log` — проверки здоровья и перезапуски

Отчёт по журналу:

```bash
mkdir -p /tmp/lp && tar -xzf research/data/lp_container_runs.tgz -C /tmp/lp
```

```bash
LP_LP_DIR=/tmp/lp/lp1 python -m polybot lp-phase1 paper
```

# Правила paper-исполнений на одних данных, 4 декабря (H13 v2)

`queue_rule_check_2026-12-04.json` — итог `research/tools/queue_rule_check.py` за 5 ч (80 рынков, 3600 опросов книги,
9730 сделок): рынки, fills и markout по правилам `front` / `carry` / `back` / `back3`, проверка времени ленты
(`timing`) и чувствительность к интервалу. Разбор — `research/PREREG_H13_V2.md`, раздел 9.2. Сырые книги (67 МБ) в git
не входят.
