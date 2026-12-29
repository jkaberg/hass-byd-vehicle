<p align="center">
  <img src="custom_components/byd_vehicle/brand/logo.png" alt="BYD" width="240">
</p>

# BYD Vehicle for Home Assistant

See and control your BYD in Home Assistant: battery and range, charging, climate, locks, location and more. It uses the same cloud as the BYD app, so there is no extra hardware to install.

[![GitHub Release](https://img.shields.io/github/v/release/jkaberg/hass-byd-vehicle)](https://github.com/jkaberg/hass-byd-vehicle/releases)
[![Home Assistant Marketplace](https://img.shields.io/badge/Home%20Assistant-Marketplace-18BCF2.svg)](https://www.home-assistant.io/integrations/marketplace/)
[![Hassfest](https://github.com/jkaberg/hass-byd-vehicle/actions/workflows/hassfest.yaml/badge.svg)](https://github.com/jkaberg/hass-byd-vehicle/actions/workflows/hassfest.yaml)
[![Marketplace Validation](https://github.com/jkaberg/hass-byd-vehicle/actions/workflows/hacs.yaml/badge.svg)](https://github.com/jkaberg/hass-byd-vehicle/actions/workflows/hacs.yaml)
[![License](https://img.shields.io/github/license/jkaberg/hass-byd-vehicle)](LICENSE)
[![Matrix](https://img.shields.io/matrix/hass-byd-vehicle%3Akaberg.me?server_fqdn=matrix.kaberg.me&fetchMode=summary)](https://matrix.to/#/#hass-byd-vehicle:kaberg.me)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/jkaberg)

[Features](#features) · [Installation](#installation) · [Setup](#initial-setup) · [Actions](#actions) · [Example](#example-automation) · [Limitations](#good-to-know) · [Help](#help)

## Features

- **Battery and range:** charge level, range, charging state, time to full, power and energy consumption. Fuel level and fuel range on hybrids.
- **Charging:** start charging, and set the car's charging schedule.
- **Climate:** start and stop the A/C, set temperature and fan speed, fresh air or recirculation, seat heating and ventilation, steering wheel heating and battery heating.
- **Climate plans:** create, change, run and schedule the plans from the BYD app.
- **Doors and windows:** lock and unlock, open and close windows and trunk, and see what is open.
- **Location:** a device tracker for the map and zones, plus flash lights and find car.
- **Health:** tire pressures, warnings, firmware updates and service history.
- **Push updates:** changes arrive over MQTT when BYD sends them, with polling as the fallback.
- **Several cars:** each car on the account gets its own device and poll intervals.

What you get depends on the car, the region and, for a shared car, the permissions the owner gave you. Features the car reports as unsupported are left out.

## Requirements

- A BYD account with the car added in the BYD app. Accounts from 101 countries can be selected during setup.
- A control PIN set in the BYD app, if you want to control the car and not only read from it.
- An up to date Home Assistant. The current version is tested with 2026.11.

## Installation

### Option 1: Marketplace

[![Open your Home Assistant instance and open BYD Vehicle in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=jkaberg&repository=hass-byd-vehicle&category=integration)

1. Select the button above. Or go to **Settings** > **Marketplace** and search for **BYD Vehicle**.
2. Select **Install**, check the version and select **Install** again.
3. Restart Home Assistant if it asks you to.

The [Marketplace](https://www.home-assistant.io/integrations/marketplace/) is built into Home Assistant 2026.11 and newer. On an older version, update Home Assistant first or install manually.

### Option 2: Manual

1. Copy `custom_components/byd_vehicle/` from the [latest release](https://github.com/jkaberg/hass-byd-vehicle/releases/latest) into `custom_components/` in your Home Assistant config directory. Create the directory if needed.
2. Restart Home Assistant.

### Try a beta

New features may be released as a beta first (eg `0.0.118-beta.1`), so they can be tested on real cars. You only get them if you opt in:

1. Go to **Settings → Devices & services → Marketplace** and open the **BYD Vehicle** device.
2. Enable the **Pre-release** switch entity (it's disabled by default), wait a minute and turn it on.
3. Install the beta like any other update and restart Home Assistant.
4. Report back on the issue that mentions the beta - which car you have, and what worked or didn't.

You will be offered the stable version when it's released, also if you turn the switch off again. To go back before that, restore a backup from before the beta.

## Initial setup

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=byd_vehicle)

Click the button above, or go to **Settings → Devices & services → Add integration** and pick **BYD Vehicle**. Everything is set up in the UI.

> [!TIP]
> Use a dedicated BYD account for the integration, that way you won't be logged out from the BYD app on your main account - see [here](https://www.youtube.com/watch?v=DRzsjYHjlqQ) for instructions.

> [!IMPORTANT]
> If you intend to control the car via the integration (turn on/off A/C, lock the car etc.), it's crucial that you set up an operation/control PIN in the BYD app prior to setting up this integration. This also applies if you use a dedicated account for the integration, which means the dedicated account must also set a control PIN.

| Field | Required | Default | Description |
|---|---|---|---|
| Username | Yes | - | BYD account username (email/phone). |
| Password | Yes | - | BYD account password. The BYD app only uses the first 21 characters, see below. |
| Country | Yes | United Kingdom | Country used for country code and language. |
| Control PIN | No | - | Optional PIN used for remote commands. |
| Climate duration | No | 10 | Climate run time in minutes. |
| MQTT push updates | No | On | Receives command results and telemetry pushes over MQTT. |
| Show BYD inbox messages as notifications | No | Off | Polls the account inbox (at most every 15 min) and posts new messages, eg charging started/stopped, as HA notifications. Adds a "Latest notification" sensor. |
| Debug dump API responses | No | Off | Writes API request/response traces for troubleshooting. |

> [!TIP]
> If you get invalid authentication, verify credentials first, then verify selected country.

> [!WARNING]
> The BYD app silently cuts passwords off after 21 characters, both when the account is created and at login. If your password is longer (eg one generated by a password manager), your real password is only the first 21 characters, so enter just those here. See [#147](https://github.com/jkaberg/hass-byd-vehicle/issues/147#issuecomment-4603235378).

## Actions

| Action | What it does |
|---|---|
| `byd_vehicle.start_charging` | Start charging now. |
| `byd_vehicle.save_charging_schedule` | Set the whole charging schedule: start, end or until full, and which days. |
| `byd_vehicle.list_climate_plans` | Return the climate plans. |
| `byd_vehicle.create_climate_plan`, `update_climate_plan`, `delete_climate_plan` | Manage climate plans. |
| `byd_vehicle.run_climate_plan` | Run a climate plan now. |
| `byd_vehicle.set_default_climate_plan` | Make a climate plan the default. |
| `byd_vehicle.fetch_realtime`, `fetch_gps`, `fetch_hvac`, `fetch_charging`, `fetch_energy` | Read from the BYD cloud now. Mostly for troubleshooting. |

All fields are described under **Developer Tools → Actions**.

## Example automation

Warm up the car at 07:00 on weekdays when it's below 5 °C outside. Replace the entity ids with your own:

```yaml
alias: Warm up the car
triggers:
  - trigger: time
    at: "07:00:00"
conditions:
  - condition: time
    weekday: [mon, tue, wed, thu, fri]
  - condition: numeric_state
    entity_id: sensor.outdoor_temperature
    below: 5
actions:
  - action: climate.set_temperature
    target:
      entity_id: climate.your_car_climate
    data:
      temperature: 22
  - action: climate.set_hvac_mode
    target:
      entity_id: climate.your_car_climate
    data:
      hvac_mode: heat_cool
```

## Good to know

- **Cloud only.** If the BYD cloud is down, or the car has no signal, values are old and commands fail.
- **Polling uses battery.** Frequent polling can drain the car noticeably. Telemetry and GPS are read every 5 minutes by default, and both intervals are entities you can change from automations. There is also a switch to turn polling off.
- **Charging can be started, not stopped.** BYD's cloud has no working stop command.
- **Settings are never guessed.** Changing one part of the charging schedule, climate or night auto-upgrade sends the rest along. If the car hasn't reported the rest, you get an error and nothing is sent.
- **Mapping is still ongoing.** A few API values are not confirmed on every model, see [pyBYD#20](https://github.com/jkaberg/pyBYD/issues/20).

## Removal

1. Go to **Settings → Devices & services → BYD Vehicle**, open the menu (**⋮**) and select **Delete**.
2. Open **BYD Vehicle** in **Settings → Marketplace**, open the menu (**⋮**) and select **Uninstall**. If you installed manually, delete `custom_components/byd_vehicle/`. Restart Home Assistant.

## Help

- [Troubleshooting](docs/TROUBLESHOOTING.md), including how to get debug logs
- [Report a bug or request a feature](https://github.com/jkaberg/hass-byd-vehicle/issues/new/choose)
- [Matrix chat](https://matrix.to/#/#hass-byd-vehicle:kaberg.me)
- [Contributing](docs/CONTRIBUTING.md)

Built on [pyBYD](https://github.com/jkaberg/pyBYD), which can be used on its own.

## Disclaimer

This is an unofficial project, not affiliated with or endorsed by BYD. BYD and its logo are trademarks of their owner. You are responsible for the commands you send to your car.
