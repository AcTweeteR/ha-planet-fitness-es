# Planet Fitness España for Home Assistant

[![CI Validation](https://github.com/AcTweeteR/ha-planet-fitness-es/actions/workflows/validate.yml/badge.svg)](https://github.com/AcTweeteR/ha-planet-fitness-es/actions/workflows/validate.yml)
[![Latest Release](https://img.shields.io/github/v/release/AcTweeteR/ha-planet-fitness-es?label=version)](https://github.com/AcTweeteR/ha-planet-fitness-es/releases/latest)
[![Minimum Home Assistant](https://img.shields.io/badge/Home%20Assistant-2026.11%2B-41BDF5?logo=home-assistant&logoColor=white)](https://www.home-assistant.io/)
[![MIT License](https://img.shields.io/badge/license-MIT-blue)](../LICENSE)

> **Documentación en español:** [README.md](../README.md)

Independent community integration for **Home Assistant** connecting strictly over verified HTTPS to the official **Planet Fitness España** member portal (`https://miembro.planetfitness.es/`). Track **PF Cuts** appointment availability, receive anti-spam smart alerts, monitor club opening hours, group classes, live and historic occupancy, and optionally manage personal bookings.

> This is an independent community project not affiliated with Planet Fitness, MySports, Sport Alliance, or Home Assistant.

<p align="center">
  <a href="https://my.home-assistant.io/redirect/marketplace_repository/?owner=AcTweeteR&repository=ha-planet-fitness-es&category=integration" target="_blank" rel="noreferrer">
    <img src="https://my.home-assistant.io/badges/marketplace_repository.svg" alt="Open repository in Home Assistant Marketplace" />
  </a>
  <a href="https://my.home-assistant.io/redirect/config_flow_start/?domain=planet_fitness_es" target="_blank" rel="noreferrer">
    <img src="https://my.home-assistant.io/badges/config_flow_start.svg" alt="Add integration to Home Assistant" />
  </a>
</p>

## Requirements

- **Home Assistant Core**: `2026.11.0` or newer (tested against `2026.11.3` and `2026.12.2` / `2026.12.3`).
- Zero external runtime dependencies or sidecar containers (pure async `aiohttp` with isolated per-entry cookie jars and 6-hour static metadata caching).

## Capabilities Summary

| Capability | Public mode | Member mode | Details |
| --- | --- | --- | --- |
| **PF Cuts availability** | Yes | Yes (with membership eligibility) | Next slot, slot counts (today / tomorrow / 7d / 14d / horizon up to 28d in <=7d chunks), weekday & time-window filters, official portal link. |
| **Autonomous watches & smart alerts (0 AI)** | Yes (notify) | Yes (notify, select, or opt-in auto-book) | 100% local HAOS watch engine (`notify_only`, `notify_and_select`, `auto_book`, `better_slot`), 0 periodic LLM calls, adaptive `15/10/5 min` polling, shared HTTP fetch, full-slot time-window matching, club-timezone expiry, and deterministic local reply parser (`handle_reply`). |
| **Club opening hours** | Yes | Yes | Exact boundary updates on club timezone (`Europe/Madrid`, `Atlantic/Canary`), CET/CEST DST and holiday closures. |
| **Group classes** | Yes | Yes | Dedicated `Club classes` calendar and next-class sensor. |
| **Live & historic occupancy** | If revealed publicly | Yes (when `utilization/reveal=true`) | Live %, observed today bars separated from future placeholders, rolling trend, vs-historic comparison, 1h/2h/tomorrow best windows, and special holiday hours detection. |
| **My bookings** | No | Yes | Dedicated `My bookings` calendar and `list_bookings` action. |
| **Booking, cancellation & confirmations** | No | Granular opt-in (disabled by default) | Separate options (`allow_booking_writes`, `allow_auto_booking`, `allow_contingent_booking`), exact `Decimal` cost & currency, independent contingent/voucher acknowledgment even at `0.00`, immutable `BookingsFetchResult` preventing false cancellations on incomplete records, and two-step single-use confirmation tokens. |
| **Attendance & membership** | No | Opt-in (disabled by default) | Weekly/30d/yearly visits, streak, days since last visit, and non-sensitive plan/renewal summary. |
| **Digital QR entry pass** | No | Not exposed on web portal | Use the official *Planet Fitness España II* mobile app. See [Capability Matrix](CAPABILITY_MATRIX.md). |

## Installation & Updates

1. Click **Open repository in Home Assistant Marketplace** above (or go to **Settings → Marketplace → Add from link** and enter `https://github.com/AcTweeteR/ha-planet-fitness-es`).
2. Install the latest stable version and restart **Home Assistant Core** when prompted.
3. Add **Planet Fitness España** from **Settings → Devices & Services → Add Integration**.
4. You can switch between Public and Member mode, change clubs, or update monitored services anytime via **Reconfigure** without losing options or creating duplicate entries.

## Further Reading

- [Automations & Voice/Chat Assistants](AUTOMATIONS.md)
- [Native Lovelace Dashboard Example](DASHBOARD.md)
- [Capability Matrix & Provider Limits](CAPABILITY_MATRIX.md)
- [FAQ, Troubleshooting & Privacy](FAQ.md)
- [Changelog](../CHANGELOG.md) · [Release & Rollback Guide](RELEASES.md) · [Third-Party Attribution](../THIRD_PARTY.md)
