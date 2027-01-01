# ble-scale

Reads a Tuya smart scale directly over Bluetooth LE. Run it as a small web app that sends every
weighing to [HealthLog](https://github.com/MBombeck/HealthLog), or as a command line tool.

Weighings never pass through Tuya. Its cloud is needed once, to get your scale's encryption key.

## Run with Docker

Needs Linux with a Bluetooth adapter and BlueZ (`bluetoothctl show` should say `Powered: yes`).

```sh
mkdir -p ble-scale/data && cd ble-scale
curl -LO https://raw.githubusercontent.com/AchrafBardan/ble-scale/main/docker-compose.yml
echo "WEB_PASSWORD=$(openssl rand -hex 12)" > .env

docker compose run --rm ble-scale setup    # once: scan a QR code with the Smart Life app
docker compose up -d
```

Open `http://HOST:8099`. The user name can be anything; the password is in `.env`. The page is plain
HTTP, so put it behind a TLS proxy if it leaves your own network. `data/` must be writable by uid
1000, or set `PUID` and `PGID` in `.env`.

### HealthLog

In HealthLog, go to **Settings > API & Tokens** and create a **Measurement ingest token**. Paste it
in the web app under **HealthLog**. That token can add readings but cannot read any.

- Weight is sent by default. Body estimates are opt-in: fat (% and kg), fat-free, muscle and bone mass,
  body water and visceral fat.
- Resting energy (BMR) and protein have no suitable built-in type. To send them, create a custom metric
  for each in HealthLog and paste the address of its page in the web app.
- If HealthLog is down, readings wait and are retried every minute.
- A weighing is held for you to confirm when it differs more than 5 kg from the last one (probably
  someone else), or when the scale stored it without a date.
- Weighings from before you connected HealthLog are not sent, but each has a **Send** button.

If HealthLog runs on the same host, its address is `http://host.docker.internal:PORT`.

## Command line

```sh
python3 -m venv .venv && .venv/bin/pip install -U pip && .venv/bin/pip install -e '.[dev]'
.venv/bin/ble-scale scan           # is the scale reachable? step on it while this runs
.venv/bin/ble-scale setup          # once: get the key by QR login
.venv/bin/ble-scale read           # print weighings; --json, --once
.venv/bin/ble-scale serve          # the web app
```

For body estimates in `read`, give `setup` **your own** `--height CM`, `--birth-date YYYY-MM-DD` and
`--sex M|F`.

`setup` logs in like Home Assistant's Tuya integration does, using its public client id, and logs
out again. With an active Tuya IoT Core subscription you can use `setup --iot --region eu` instead.
The key is saved in `config.json`. Re-adding the scale in the app changes it, so run `setup` again
after that.

## About the numbers

The scale measures weight and body resistance. BMI is calculated; the other body values are **estimates** with the formulas of Etekcity's foot-to-foot scales (documented by
[etekcity_esf551_ble](https://github.com/ronnnnnnnnnnnnn/etekcity_esf551_ble)). They need your height,
birth date and sex, and mostly follow your BMI. Tuya's own formulas are not public, so its app shows
somewhat different numbers. This is not medical advice.

## Troubleshooting

- **Scale not listed in `setup`**: open the scale in the Smart Life app, find its Device
  Information page, copy the **Virtual ID** and run `setup --device-id VIRTUAL_ID`.
- **Scale not found**: close the phone app, as the scale accepts one connection at a time. Some Tuya
  scales only use Bluetooth for setup and send weighings over Wi-Fi; those cannot work.
- **Weight off by a factor of 10**: set `"weight_divisor"` (raw units per kg) in `config.json`.
- **Not a Tuya scale**: `ble-scale dump ADDRESS` prints its raw notifications.

Tested with a Silvergear smart scale (Tuya `FD50` firmware). The older `A201` firmware is only tested
against a simulated scale.

## Credits

The scale data model comes from [tuya_scale](https://github.com/Korkuttum/tuya_scale) and
[tuya_body_fat_scale](https://github.com/Korkuttum/tuya_body_fat_scale). The BLE protocol follows
[ha_tuya_ble](https://github.com/PlusPlus-ua/ha_tuya_ble) (MIT, © 2023 PlusPlus-ua) and
[Tuya-BLE](https://github.com/ShonP40/Tuya-BLE) (MIT, © 2025 Shon). Not affiliated with Tuya.
