# hh-autoapply

Автоматические отклики на вакансии hh.ru от своего личного аккаунта: поиск по
фильтрам, генерация сопроводительных писем через Claude, учёт в SQLite,
дневные лимиты и антибан-паузы.

## Важный контекст

В декабре 2025 hh.ru ограничил публичный API для соискателей: эндпоинты
`/resumes/*` заблокированы, а `POST /negotiations` работает нестабильно (может
отдавать 403). Поэтому приложение двухрежимное:

- **Режим A (`mode: api`)** — официальный API `api.hh.ru` через OAuth-токен.
  Пробуй его первым.
- **Режим B (`mode: browser`)** — Playwright с сохранённой сессией
  (`storage_state`), эмуляция действий пользователя на сайте. Включается
  вручную в `config.yaml`, если API-режим отдаёт 403 на отклики (приложение
  само подскажет в логах).

## Установка

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium        # нужно только для mode: browser и команды login
cp .env.example .env               # и заполни токены
```

## Как получить HH_ACCESS_TOKEN

1. Зарегистрируй приложение на [dev.hh.ru](https://dev.hh.ru): укажи любое имя,
   Redirect URI можно `http://localhost:8080`. Получишь `client_id` и `client_secret`.
2. Открой в браузере (подставь свой `client_id`):

   ```
   https://hh.ru/oauth/authorize?response_type=code&client_id=<client_id>&redirect_uri=http://localhost:8080
   ```

   Авторизуйся под своим аккаунтом соискателя. Тебя редиректнет на
   `http://localhost:8080/?code=XXXX` — скопируй `code` из адресной строки
   (страница может не открыться, это нормально — код уже в URL).
3. Обменяй код на токен:

   ```bash
   curl -X POST https://api.hh.ru/token \
     -d grant_type=authorization_code \
     -d client_id=<client_id> \
     -d client_secret=<client_secret> \
     -d redirect_uri=http://localhost:8080 \
     -d code=<code>
   ```

   Из ответа возьми `access_token` и положи в `.env` как `HH_ACCESS_TOKEN`.

## Как узнать resume_id

Открой своё резюме на hh.ru. URL выглядит как
`https://hh.ru/resume/a1b2c3d4e5f6...` — хэш после `/resume/` и есть
`resume_id`. Впиши его в `config.yaml`.

Также в `config.yaml` обязательно поменяй `user_agent` на свой email — без
корректного User-Agent hh отдаёт 400.

## Запуск

```bash
python main.py run            # первый запуск автоматически проходит в dry-run
python main.py run --dry-run  # проверка фильтров без отправки откликов
python main.py run --live     # реальная отправка (нужно явно при первом запуске)
python main.py stats          # статистика за сегодня / всего + конверсия
python main.py manual         # вакансии для ручной обработки (тесты, внешние сайты)
python main.py sync           # подтянуть статусы откликов (приглашение/отказ) из hh
```

Первый запуск всегда выполняется в dry-run: посмотри в логах, какие вакансии
попали в выборку, подправь `blacklist_keywords` / `blacklist_companies`, и
только потом запускай `run --live`.

Вакансии со статусом `manual` (обязательный тест, отклик на внешнем сайте,
ошибки 400) дополнительно выгружаются в `manual_review.csv` — их нужно пройти
руками.

## Режим browser

Если API-режим отдаёт 403 на отклики (в логах будет предупреждение):

1. Сохрани сессию: `python main.py login` — откроется окно браузера, войди в
   аккаунт hh.ru и нажми Enter в терминале. Сессия сохранится в
   `storage_state.json`.
2. Поставь `mode: "browser"` в `config.yaml` и запускай как обычно.

Селекторы страниц hh.ru вынесены в константы в начале
`src/appliers/browser.py` — если hh обновит вёрстку, поправь их там.
При любой капче или редиректе на проверку запуск немедленно останавливается —
обход капчи не выполняется, подожди до следующего дня.

### Вопросы работодателя

Если в форме отклика есть текстовые вопросы, при
`cover_letter.answer_questions: true` бот отвечает на них через Claude
(коротко, на основе твоего профиля, без выдумок — если Claude недоступен,
вакансия уходит в manual_review). Вопросы с вариантами выбора
(радиокнопки/чекбоксы) автоматизировать нельзя — такие вакансии всегда
попадают в manual_review с причиной `questions_with_choices`. Отправленные
письма и ответы сохраняются в журнале (колонка `message`), так что всегда
можно посмотреть, что именно ушло работодателю. В API-режиме вакансии с
обязательными вопросами отклоняются самим hh (400) и тоже уходят в manual.

## Сопроводительные письма

Если задан `ANTHROPIC_API_KEY` и `cover_letter.use_claude: true`, письмо
генерируется Claude по данным вакансии и твоему профилю из
`cover_letter.profile`. Если API недоступен — используется
`fallback_template`. В обоих случаях текст проходит санитайзер: вырезаются
любые ссылки (антиспам hh) и markdown, длина обрезается до 1000 символов.

## Отслеживание результатов

`python main.py sync` забирает список переговоров из `GET /negotiations` и
проставляет отправленным откликам статус: `response` (без ответа),
`invitation` (приглашение), `discard` (отказ). После этого `python main.py stats`
показывает конверсию по отправленным откликам. Запускай раз в день.

## Лимиты и антибан

- `max_per_day` держи в диапазоне 100–150 (жёсткий лимит hh ~200/сутки,
  ~3000/месяц) — не выжимай максимум.
- Паузы между откликами 5–15 секунд, отклики строго последовательные.
- 429 от hh → автоматический backoff 30с → 60с → 120с, затем остановка запуска.
- Появилась капча → остановка на день, не пытайся обходить.
- Отклики уходят лучше утром 9:00–11:00 МСК, пн–ср.

## Структура

```
config.yaml            настройки поиска, лимитов, писем
.env                   HH_ACCESS_TOKEN, ANTHROPIC_API_KEY
main.py                CLI: run / stats / manual / login
src/
  config.py            загрузка config.yaml + .env
  models.py            SQLAlchemy: Vacancy, Application (+ операции с БД)
  search.py            поиск и пагинация api.hh.ru
  filters.py           логика скипов и manual_review
  cover_letter.py      Claude + санитайзер писем
  appliers/
    base.py            интерфейс Applier, ошибки остановки запуска
    api.py             режим A: POST /negotiations
    browser.py         режим B: Playwright + storage_state
  report.py            отчёт по запуску, manual_review.csv, stats
```

Примечание: повторно не рассматриваются только вакансии со статусом
`applied` и `manual`. Скипы (blacklist и т.п.) пересматриваются на каждом
запуске — если поменял blacklist, вакансия снова попадёт в выборку; в журнале
на неё хранится одна строка со свежей причиной скипа.
