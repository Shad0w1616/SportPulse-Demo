# SportsPulse — портфолио

Хоккейный агрегатор на FastAPI и PostgreSQL. SportsPulse собирает публикации, отмечает упомянутые клубы и игроков и объединяет сообщения о том же событии. В каталоге можно подписаться на команду или игрока и читать новости о них в личной ленте.

## Демо

Запустите из корня репозитория с Python 3.10 или новее.

```bash
python3 demo.py
```

Откройте [локальную ленту](http://127.0.0.1:8000/#news). Раскройте текст новости, перейдите к профилям её источников, измените подписку или добавьте карточку в избранное. Команды, игроки и публикации вымышлены. Демо слушает только `127.0.0.1`, хранит изменения в памяти и работает без аккаунта, базы и внешних сервисов.

## Исходники и развёртывание

| Где | Что находится |
| --- | --- |
| [backend/app/news](backend/app/news/) | Сбор, поиск упоминаний, объединение сюжетов и ленты |
| [backend/app/dashboard_ui](backend/app/dashboard_ui/) | Веб-интерфейс с каталогом, подписками, избранным и профилями |
| [backend/migrations](backend/migrations/) | Схема PostgreSQL и миграции Alembic |
| [deploy/lab](deploy/lab/README.md) | Практикум для Minikube и OpenShift Sandbox |
| [scripts](scripts/) | Генерация манифестов, проверка образа, релиз и откат |

[Архитектура](docs/architecture.md) · [API](docs/api-contract.md) · [OpenShift](docs/openshift.md) · [Тесты и CI](docs/testing.md) · [Допуски источников](docs/sources.md)

Полное приложение использует Python 3.12 и PostgreSQL 17. Для почтового подтверждения, реальных источников и Telegram-доставки нужны отдельные настройки оператора. В репозитории есть схемы и тестовые примеры. Рабочие учётные записи, резервные копии, скопированные публикации и медиа здесь отсутствуют.

## Проверки полного приложения

```bash
docker compose -f compose.test.yaml build api
docker compose -f compose.test.yaml up -d --wait db
docker compose -f compose.test.yaml run --rm api pytest -q
node --test backend/tests/*.test.cjs
```

Тестовый Compose использует отдельную PostgreSQL с временным хранилищем. [GitHub Actions](.github/workflows/ci.yaml)
