<p align="center">
  <img src="assets/readme-hero.svg" alt="Zakupki Agent" width="100%">
</p>

<h1 align="center">Закупочный агент (Zakupki Agent)</h1>

<p align="center">
  <a href="https://github.com/LookForExcuses/zakupki-agent/releases/latest"><img src="https://img.shields.io/badge/release-v1.0.0-F59E0B?style=flat-square&labelColor=0D1117" alt="Release v1.0.0"></a>
  <a href="https://github.com/LookForExcuses/zakupki-agent/releases"><img src="https://img.shields.io/github/downloads/LookForExcuses/zakupki-agent/total?style=flat-square&label=downloads&color=34D399&labelColor=0D1117" alt="GitHub Downloads"></a>
  <a href="https://github.com/LookForExcuses/zakupki-agent/actions/workflows/ci.yml"><img src="https://github.com/LookForExcuses/zakupki-agent/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white&labelColor=0D1117" alt="Python 3.11+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-64748B?style=flat-square&labelColor=0D1117" alt="MIT License"></a>
</p>

<p align="center">
  <a href="https://t.me/aidevsecopsbot"><img src="https://img.shields.io/badge/Telegram-@aidevsecopsbot-26A5E4?style=flat-square&logo=telegram&logoColor=white&labelColor=0D1117" alt="Telegram"></a>
  <a href="https://x.com/ViceBuilder"><img src="https://img.shields.io/badge/X-@ViceBuilder-F8FAFC?style=flat-square&logo=x&logoColor=white&labelColor=0D1117" alt="X @ViceBuilder"></a>
  <a href="https://www.youtube.com/@SynapseAIBlog"><img src="https://img.shields.io/badge/YouTube-SYNAPSE_%2F%2F_AI_%26_Web3-FF0000?style=flat-square&logo=youtube&logoColor=white&labelColor=0D1117" alt="YouTube SYNAPSE"></a>
  <a href="https://www.youtube.com/@achtoesli-days"><img src="https://img.shields.io/badge/YouTube-%D0%A7%D1%82%D0%BE_%D0%95%D1%81%D0%BB%D0%B8%3F-FF0000?style=flat-square&logo=youtube&logoColor=white&labelColor=0D1117" alt="YouTube Что Если?"></a>
  <a href="https://www.instagram.com/synapsai_dev/"><img src="https://img.shields.io/badge/Instagram-@synapsai__dev-E4405F?style=flat-square&logo=instagram&logoColor=white&labelColor=0D1117" alt="Instagram"></a>
</p>

> *English summary:* Local Python public procurement & tender monitor with Playwright ETP adapters, citation-grounded RAG document extraction, and Telegram digest delivery (`109` passing tests).

Локальный монитор публичных закупок. Он собирает карточки, читает документы в заданных лимитах, просит модель разложить факты с цитатами и приносит результат в Telegram.

Заявку агент не подаёт. Ставку не делает. Кнопки в чате ставят разбор в очередь или сохраняют оценку человека. Участие решает человек.

Код рассчитан на запуск из клона этого репозитория. Другому агенту достаточно [AGENTS.md](AGENTS.md): там команды, запреты и порядок проверки.

## Что нужно

- Python 3.11+
- Chromium для Playwright
- Ключ [OpenRouter](https://openrouter.ai/docs/api_reference/overview)
- Telegram-бот и числовые `TELEGRAM_CHAT_ID` и `TELEGRAM_USER_ID`
- Для части коммерческих площадок — маршрут, с которого они открываются. С одной домашней сети 27.10.2026 часть ЭТП не отвечала. Это записано в [docs/sources.md](docs/sources.md), а не спрятано в «пустую выдачу»

Видеокарта не нужна: модель вызывается по API.

## Поднять у себя

Каталог без пробелов.

```bash
git clone https://github.com/LookForExcuses/zakupki-agent.git
cd zakupki-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
.venv/bin/python scripts/setup.py
cp config.example.json config.runtime.json
```

`scripts/setup.py` пишет `.env` (режим `0600`) и не печатает ключи. Если `.env` уже лежит, скрипт его не трогает.

Пример профиля в `config.example.json` и правила в `prompts/analysis.md` — стартовая точка под небольшую компанию, а не ваш договор. Перед боевым запуском замените организацию, географию, запросы, стоп-слова и денежные пороги. Чужой профиль будет присылать чужие закупки.

Проверка, что копия жива:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -q
scripts/run.sh doctor
scripts/run.sh collect --source mos
scripts/run.sh status
```

`doctor` не доказывает, что ключ принят площадкой или OpenRouter. Он проверяет, что зависимости и поля на месте.

Дальше по одному шагу, без фоновых служб:

```bash
scripts/run.sh worker
scripts/run.sh deliver
scripts/run.sh bot
```

Для постоянной работы на Linux: `bash deploy/install.sh` от обычного пользователя с sudo. Скрипт ставит venv, Chromium, Tesseract (rus+eng), LibreOffice и systemd-службы. На момент публикации автор его на сервере не запускал.

На macOS: `bash deploy/install-macos.sh`. Службы называются `com.zakupki-agent-*`. Чужие агенты в launchd скрипт не выгружает. Сборщики сами не стартуют: сбор вручную, команда `refresh` или кнопка в боте. Ноутбук в сне не собирает площадки, пока не проснётся.

Не держите два процесса `bot --loop` на одном токене.

## Как это работает

Четыре независимых контура.

1. `collect` сохраняет страницу выдачи до анализа. Повтор страницы и упор в лимит страниц помечают проход неполным. Таймаут — это таймаут, не «ничего не нашлось».
2. `worker` берёт задание, достаёт фрагменты текста и зовёт модель из секции `ai`. В примере это `deepseek/deepseek-v4-flash` через OpenRouter. Ответ — JSON. Факт без цитаты из фрагмента отбрасывается. Если цитаты на работу нет, вердикт не остаётся «подходит». Неизменённый фрагмент второй раз не оплачивается: ответ лежит в SQLite-кэше.
3. `deliver` отправляет очередь в Telegram. После ошибки будет повтор. Если ответ сети потерялся уже после отправки, сообщение может прийти дважды. API не обещает exactly-once.
4. `bot` принимает команды только от указанных chat id и user id.

Кнопки: подробный анализ, документы, подходит, не подходит. «Документы» перечитывает приложения и возвращает цитаты. Файлы в чат не пересылаются. Оценка человека копится для разметки и сама фильтры не переписывает.

Команды бота: `/help`, `/summary`, `/status`.

`backfill` кладёт историю в базу и в очередь анализа, но не шлёт старые карточки мгновенными уведомлениями. `report` печатает распределения и неизвестные поля. Он не считает прибыль: себестоимости в карточке нет.

Если в конфиге задан `ai.monthly_limit_usd`, перед запросом резервируется верхняя оценка по длине текста и потолку цены. В примере лимит `null`: потолка нет, его нужно поставить самому. Когда резерв не влезает в остаток, поиск не останавливается. Карточка остаётся в базе, анализ ждёт.

Чтение документов ограничено числом файлов, страниц, байт и глубиной архива. DOC/XLS конвертирует LibreOffice во временном профиле. Это не песочница для вредоносных вложений. На сервере держите отдельного пользователя.

Запросы к OpenRouter и Telegram идут с обычной проверкой сертификата. У ЕИС флаг `sources.eis.ignore_https_errors` в примере равен `true`: без корневого сертификата Минцифры площадка иначе не открывается, и флаг касается только её браузера. Карточки коммерческих ЭТП (ТЭК-Торг, ЭТП ГПБ, ОТС, B2B-Center, Фабрикант, ЗаказРФ, Сбербанк-АСТ, Росэлторг) читаются в отдельном контексте, где проверка сертификата браузера выключена. Это не настройка TLS всей машины. Не выключайте HTTPS на системе целиком.

Выгрузка в свою CRM — отдельный шаг. `python -m zakupki export` печатает JSON. `scripts/zakupki-push.py` шлёт его на endpoint, который вы передали. Адрес CRM в репозиторий не зашит.

Кнопка «мои закупки» читает `docs/research-selection.json` и `docs/ai-research-map.json`. В репозитории лежит пример с адресом `example.com`, чтобы тест и формат файла были на месте. Свой список подставляете сами. Если файлов нет, бот отвечает, что список пуст, и остальной мониторинг работает.

## Площадки

Полная таблица и дата проверки: [docs/sources.md](docs/sources.md).

Кратко, по живому проходу 27.10.2026:

- ЕИС и портал поставщиков Москвы
- ЭТП ГПБ, ОТС, B2B-Center, ТЭК-Торг, Фабрикант, ЗаказРФ, Сбербанк-АСТ

У каждой свои ограничения: JS-выдача, расчётный срок, региональный фильтр, сертификат. Росэлторг в том прогоне не был отдельным сбором корпоративных секций. Берёзка и РТС-маркет адаптером с подтверждённой выдачей не закрыты. Площадки СНГ в документе отмечены как доступные по сети и без адаптера.

08.12.2026, в день открытия репозитория, эти проходы заново не запускались. «Адаптер есть» не значит «сегодня площадка ответила».

## Чего в репозитории нет

Сюда не входят рабочие секреты, база, логи, резервные копии, разборы конкретных извещений, цены поставщиков и коммерческие предложения. Старые скрипты `monitor.py` / `eis_client.mjs` тоже не входят: рабочий вход — `python -m zakupki`.

`.gitignore` закрывает `.env`, `config.json`, `config.runtime.json`, `data/`.

## Проверка тестами

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -q
python3 -m compileall -q zakupki
bash -n scripts/run.sh deploy/install.sh deploy/install-macos.sh
```

Отключение автозагрузки плагинов pytest нужно, если в окружении стоит посторонний `web3`. Сами тесты его не используют.

`evaluate` сравнивает предсказания с файлом разметки. Целевой recall на размеченной выборке в коде описан как цель. На публикации этой выборки нет, и цифра 95% здесь не заявлена как измеренная.

## Лицензия

MIT. См. [LICENSE](LICENSE).
