# Vitalis

[中文](README.md) · [Quickstart](docs/quickstart.md) · [Architecture](docs/architecture.md) · [Documentation](docs/README.md)

Vitalis is a self-hosted, pre-release tool that compares Zepp sleep, activity and workout records with your own recent patterns. Reports run locally. PushPlus delivery is optional. Enabling [Hermes review](docs/agents.md#逐夜回顾与独立复核) sends up to 28 nights of relevant measurements to your configured model service.

![Synthetic data for August 3–16. From Friday to Monday, sleep HRV fell to 40 ms, sleeping resting heart rate rose to 69 bpm and skin temperature deviation rose to +0.8 °C.](docs/examples/recovery-review.svg)

**Four nights across two weeks.** In this synthetic example, sleep HRV fell while resting heart rate and skin temperature rose. The 28-night review keeps Friday through Monday together. A question about the first week covers Friday through Sunday only. Wearable readings cannot establish a diagnosis.

**Sample reports in Chinese** · [Morning](docs/examples/reports/morning.md) · [Daily](docs/examples/reports/daily.md) · [Evening](docs/examples/reports/evening.md) · [Weekly](docs/examples/reports/weekly.md) · [Monthly](docs/examples/reports/monthly.md) · [Missing data](docs/examples/reports/insufficient-data.md)

## Try it locally

With Python 3.11–3.13 and uv 0.12.9, run these commands from the repository root. Then open `.tmp/vitalis-preview/morning.html` in your browser. The demo needs no credentials and sends no notifications.

```sh
uv sync --locked --extra dev
uv run --locked --extra dev python tools/generate_report_examples.py --output .tmp/vitalis-preview
```
