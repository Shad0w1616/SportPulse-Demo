# SportsPulse

Хоккейный агрегатор на FastAPI и PostgreSQL. SportsPulse собирает публикации, отмечает упомянутые клубы и игроков и объединяет сообщения об одном событии. Подписки на команды и игроков формируют личную ленту.

![Лента SportsPulse. В одной карточке видны теги и два источника новости](docs/screenshots/news.png)

[Быстрый запуск демо](#демо) · [Minikube](deploy/minikube/README.md) · [OpenShift Sandbox](docs/openshift.md) · [Архитектура](docs/architecture.md) · [API](docs/api-contract.md)

## Демо

Запустите из корня репозитория с Python 3.10 или новее.

```bash
python3 demo.py
```

Откройте [локальную ленту](http://127.0.0.1:8000/#news). Можно раскрыть текст, открыть профили источников, изменить подписку и сохранить карточку в избранное. Скриншоты сняты с этого демо. Команды, игроки и публикации вымышлены, изменения хранятся в памяти до перезапуска.

| Каталог клубов и составов | Избранное |
| --- | --- |
| [![Каталог с поиском клубов, составом и подписками](docs/screenshots/catalog.png)](docs/screenshots/catalog.png) | [![Карточка, сохранённая в избранном](docs/screenshots/favorites.png)](docs/screenshots/favorites.png) |

[Мобильный вид ленты](docs/screenshots/mobile.png)

## Развёртывание

| Среда | Что запускается | Инструкция |
| --- | --- | --- |
| Локальное демо | Интерфейс и вымышленные данные. Достаточно Python. | [Запуск](#демо) |
| Minikube | FastAPI, PostgreSQL, Job миграций, Service, сборщик и подготовленные фоновые задачи. HTTPS через Ingress подключается отдельным шагом. | [Манифесты и команды](deploy/minikube/README.md) |
| OpenShift Sandbox | Полное приложение с HTTPS Route, проверкой образа, резервным копированием и откатом. | [Установка и сопровождение](docs/openshift.md) |

```mermaid
flowchart LR
    Browser[Браузер] --> Entry["Service · Ingress или Route"]
    Entry --> API["FastAPI · лента и каталог"]
    API --> DB[(PostgreSQL)]
    Migration["Job · Alembic и справочник"] --> DB
    News["Сборщик новостей"] --> DB
    Rosters["CronJob · составы"] --> DB
    Delivery["Обработчик Telegram"] --> DB
```

Для полной версии нужны Python 3.12 и PostgreSQL 17. Реальные источники, подтверждение почты и доставку в Telegram оператор настраивает отдельно. [Настройка SMTP](docs/email.md) · [Допуски источников](docs/sources.md)

## Исходники и тесты

| Каталог | Содержимое |
| --- | --- |
| [backend/app/news](backend/app/news/) | Сбор публикаций, распознавание упоминаний, объединение сюжетов и выдача ленты |
| [backend/app/dashboard_ui](backend/app/dashboard_ui/) | Веб-интерфейс с каталогом, подписками, избранным и профилями |
| [backend/migrations](backend/migrations/) | Схема PostgreSQL и миграции Alembic |
| [scripts](scripts/) | Генерация манифестов OpenShift, проверка образа, релиз и откат |

```bash
docker compose -f compose.test.yaml build api
docker compose -f compose.test.yaml up -d --wait db
docker compose -f compose.test.yaml run --rm api pytest -q
node --test backend/tests/*.test.cjs
```

Тестовый Compose использует отдельную PostgreSQL с временным хранилищем. [Проверки в GitHub Actions](.github/workflows/ci.yaml)
