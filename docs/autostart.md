# Автозапуск (Linux)

Создайте `/etc/systemd/system/singbox-sub-finder.service`. Замените `USER` и пути в примере. Если вы перенесли данные во внешний каталог, укажите тот же абсолютный путь в секции `[Service]` через `Environment=SINGBOX_USER_DIR=/путь/к/данным`. Для стандартного `user/` переменная не нужна. Служба должна иметь доступ на запись к своим данным.

```ini
[Unit]
Description=Sing-box subscribe runner
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=USER
WorkingDirectory=/home/USER/singbox-sub-finder
ExecStart=/home/USER/singbox-sub-finder/.venv/bin/python start.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

После создания:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now singbox-sub-finder
```
