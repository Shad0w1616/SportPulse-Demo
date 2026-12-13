# API v0.1.0

Актуальная полная схема: `GET /openapi.json`, интерфейс `/docs`.

| Область | Маршруты |
| --- | --- |
| Здоровье | `/health/live`, `/health/ready` |
| Каталог | `/api/v1/sports`, countries/leagues/seasons/teams/persons |
| Общие новости | `/api/v1/news/feed`, `/api/v1/news/stories` |
| Вход и аккаунт | `/api/v1/auth/*`, `/api/v1/me` |
| Подписки | `/api/v1/me/subscriptions` |
| Личные новости | `/api/v1/me/news`, `/api/v1/me/news/stories` |
| Уведомления | `/api/v1/me/notification-preferences` |
| Telegram | `/api/v1/telegram/webhook` и операции кабинета из OpenAPI |

Мутации аккаунта требуют HTTPS, точного `Origin` и `X-SportsPulse-CSRF: 1`.
Операторский `POST /api/v1/auth/test-inbox` дополнительно требует
`X-SportsPulse-Inbox-Key`; он скрыт в OpenAPI. Без ключа возвращается 404.
Публичная оболочка — `/`, `/news`, `/dashboard/assets/*`.
`/dashboard/data` и `/dashboard/news` проверяют сессию перед выдачей данных участника.
