# OpenShift Sandbox

Все компоненты используют образ этого репозитория. Точка запуска API —
`app.main:create_app`. `APP_ENV=production`, AUTH_ORIGIN — точный HTTPS origin,
PUBLIC_HOSTS содержит только его hostname. Ключи/пароль БД — минимум 32 символа.

Регистрация по почте требует отдельного SMTP Secret, подключённого только к API.
Настройки Gmail и других SMTP-серверов описаны в [email.md](email.md).
Без SMTP отправка отключена; операторский ящик на рабочем сайте отсутствует.
История Deployment ограничена двумя старыми ReplicaSet, чтобы обновления
не исчерпывали квоту Sandbox. Активные ReplicaSet при очистке не удаляются.

## Новая установка

```sh
export SPORTNEWS_NAMESPACE="$(oc project -q)"
export SPORTNEWS_APP=sportnews
export SPORTNEWS_STATE_DIR=../SportNews-data/openshift
python3 scripts/openshift_manifest.py secrets
oc new-build --name="$SPORTNEWS_APP" --binary --strategy=docker
oc start-build "$SPORTNEWS_APP" --from-dir=backend --follow
oc create secret generic "$SPORTNEWS_APP-db" --from-env-file=../SportNews-data/credentials/db.env
oc create secret generic "$SPORTNEWS_APP-auth" --from-env-file=../SportNews-data/credentials/auth.env
oc create secret generic "$SPORTNEWS_APP-telegram" --from-env-file=../SportNews-data/credentials/telegram.env
oc create configmap "$SPORTNEWS_APP-observations" --from-file=khl-observations.json=../SportNews-data/khl-observations.json
python3 scripts/openshift_manifest.py route | oc apply -f -
HOST=$(oc get route "$SPORTNEWS_APP" -o jsonpath='{.spec.host}')
IMAGE=$(oc get istag "$SPORTNEWS_APP:latest" -o jsonpath='{.image.dockerImageReference}')
python3 scripts/openshift_manifest.py render --host "$HOST" --image "$IMAGE" > ../SportNews-data/resources.json
oc apply --dry-run=server -f ../SportNews-data/resources.json
oc apply -f ../SportNews-data/resources.json
oc create job "$SPORTNEWS_APP-rosters-initial" --from=cronjob/"$SPORTNEWS_APP-rosters-daily"
```

Наблюдения — отдельный файл с реальными разрешёнными данными; не подменяйте его
синтетикой на рабочем стенде. Миграционный Job загружает только справочник.
Telegram credentials настраиваются отдельно; отправка включается явно.
TLS Route перенаправляет HTTP, БД не имеет внешнего Route, pod не требует root.

## Обновление существующего стенда

Выберите его namespace и задайте SPORTNEWS_APP фактическим именем существующих
ресурсов. Переименовывать БД и PVC для обновления кода не требуется.
Все новые процессы запускаются с APP_ENV=production; файлы наблюдений могут
оставаться в существующем mountPath, заданном через DASHBOARD_DATA_DIR.

```sh
python3 scripts/openshift_public.py test --image "$IMAGE"
oc logs job/<имя-Job>
python3 scripts/openshift_public.py publish --image "$IMAGE"
oc rollout status deployment/"$SPORTNEWS_APP-api" --timeout=180s
```

Публикация допускается только после успешного Job с тем же digest. Скрипт
сохраняет pod template, делает полный pg_dump/pg_restore и проверяет SHA-256.
Состояние, предыдущий template и резервные копии хранятся вне репозитория.
Для возврата предыдущего образа: `python3 scripts/openshift_public.py rollback`.
При обновлении воркеров меняйте image и APP_ENV вместе, включая wait-schema.
Новый image и все миграции должны быть проверены до переключения.
Для релиза с новой ревизией передайте `publish --image "$IMAGE" --migrate`.
Флаг запускает `alembic upgrade head` после проверки резервной копии.
После миграции обновите образ и wait-schema у фоновых процессов и CronJob.
При откате API на образ со старой ревизией отдельно проверьте совместимость схемы.
При изменении пула Telegram обновляйте API, news-worker и образ CronJob составов:
последний также пересчитывает привязки публикаций после изменения состава.
Старый образ CronJob не содержит новых клубных источников.

Проверки: readiness 200, главная 200, личные API без входа 401, webhook без
секрета 403, закрытые данные отсутствуют в анонимных ответах. Проверьте вход,
подписки, ленту, прочтение и уведомления. Резервные копии храните вне Sandbox.
