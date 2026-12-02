# Контакты: чужая синхронизация и уведомления «зарегистрировался в Telegram»

## На телефоне / Mac (главное)

1. **iPhone:** Настройки → Контакты → учётные записи — отключите лишние (старый iCloud бывшей), оставьте **свой** Apple ID или «На iPhone».
2. **Telegram:** Настройки → Конфиденциальность → **Синхронизация контактов** — выключите, почистите, включите снова после импорта своей книги.
3. **Уведомления «кто-то из контактов зарегистрировался»** — исчезнут, когда в списке контактов TG не будет чужих номеров.

## Экспорт **своей** книги (Mac)

Приложение **Контакты** → выделить нужные / все → **Файл → Экспорт vCard…** →  
`data/real_contacts.vcf`

## Скрипт

```bash
cd /Users/mac/Projects/cb-ai-assistant/scripts/telegram_tidy

# что сейчас в Telegram
./run.sh contacts export

# сравнение с вашей книгой (без удаления)
.venv/bin/python contacts_clean.py diff data/real_contacts.vcf

# опционально: подтянуть номера из vcf в TG
.venv/bin/python contacts_clean.py import data/real_contacts.vcf

# просмотр, кого удалим
.venv/bin/python contacts_clean.py delete-unknown data/real_contacts.vcf --dry-run

# удалить лишних (необратимо на сервере TG)
.venv/bin/python contacts_clean.py delete-unknown data/real_contacts.vcf
```

Лишние попадают в `data/contacts_unknown.json`. Контакты **без номера** в Telegram — в `contacts_no_phone.json` (решайте вручную).

## Personal в папках

После чистки контактов перезапустите:

```bash
./run.sh apply
```

Папка Personal (режим «только контакты») подтянет уже **ваш** список.