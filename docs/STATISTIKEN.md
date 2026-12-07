# Statistiken: km, geladene kWh und Verbrauch pro Woche und Monat

Diese Anleitung richtet eine Dashboard-Ansicht **Statistiken** ein und zeigt, wie
die Werte als Excel-Datei exportiert werden.

Die Auswertung nutzt die Langzeitstatistiken von Home Assistant. Sie braucht:

| Wert | Sensor | Hinweis |
| --- | --- | --- |
| Gefahrene km | Kilometerzähler (`total_mileage`) | gibt es in der Integration |
| Geladene kWh | zählender Sensor für geladene Energie (Geräteklasse `energy`, kWh) | wird automatisch erkannt, sobald es ihn gibt |
| Verbrauch laut Fahrzeug | Ø Verbrauch letzte 50 km | optional |

Ohne Sensor für geladene Energie bleiben die kWh-Spalten leer.

## Excel-Export

Der Dienst `byd_vehicle.export_statistics` schreibt eine `.xlsx`-Datei mit den
Blättern **Monate**, **Wochen** und **Info**. Jede Zeile enthält:

- Zeitraum (z. B. `KW 49/2026` oder `Dezember 2026`), Von, Bis
- Gefahrene km
- Geladene kWh
- Ø Verbrauch kWh/100 km (geladen) = geladene kWh ÷ km × 100, inklusive Ladeverluste
- Ø Verbrauch kWh/100 km laut Fahrzeug (Mittelwert im Zeitraum)

Am Ende jedes Blatts steht eine Summenzeile. Der Verbrauch wird als Excel-Formel
geschrieben und rechnet nach, wenn Werte geändert werden.

Standardmäßig umfasst der Export die letzten 12 Monate bis heute. Mit
`start_date` und `end_date` lässt sich ein anderer Zeitraum wählen.

```yaml
action: byd_vehicle.export_statistics
data:
  device_id: DEINE_GERAETE_ID
  start_date: "2026-01-01"   # optional
  end_date: "2026-12-31"     # optional
```

Die Datei landet in `/config/www/byd_statistiken/`. Danach erscheint eine
Benachrichtigung mit einem Download-Link. Der Link ist ohne Anmeldung erreichbar,
der Dateiname enthält deshalb einen zufälligen Teil. Alte Dateien kannst du in
dem Ordner löschen.

Die Geräte-ID findest du unter *Einstellungen → Geräte & Dienste → BYD Vehicle →
Gerät*: Sie steht am Ende der Adresse im Browser. Im Dienst-Editor
(*Entwicklerwerkzeuge → Aktionen*) kannst du das Fahrzeug auch direkt auswählen.

## Dashboard-Ansicht „Statistiken“

1. *Einstellungen → Dashboards → Dashboard hinzufügen* (oder ein vorhandenes
   öffnen), dann *Bearbeiten → ⋮ → Raw-Konfigurationseditor*.
2. Die Ansicht unten unter `views:` einfügen.
3. Die Platzhalter ersetzen:
   - `sensor.byd_kilometerzahler` → dein Kilometerzähler
   - `sensor.byd_geladene_energie` → dein Sensor für geladene Energie
   - `sensor.byd_verbrauch_letzte_50_km` → Ø Verbrauch letzte 50 km
   - `DEINE_GERAETE_ID` → Geräte-ID des Fahrzeugs

Es werden nur eingebaute Karten verwendet, HACS-Karten sind nicht nötig.

```yaml
  - title: Statistiken
    path: statistiken
    icon: mdi:chart-bar
    cards:
      - type: button
        name: Als Excel exportieren
        icon: mdi:microsoft-excel
        tap_action:
          action: perform-action
          perform_action: byd_vehicle.export_statistics
          data:
            device_id: DEINE_GERAETE_ID
          confirmation:
            text: Excel-Datei der letzten 12 Monate erstellen?

      - type: statistics-graph
        title: Gefahrene km pro Woche
        entities:
          - entity: sensor.byd_kilometerzahler
            name: km
        stat_types: [change]
        chart_type: bar
        period: week
        days_to_show: 84

      - type: statistics-graph
        title: Gefahrene km pro Monat
        entities:
          - entity: sensor.byd_kilometerzahler
            name: km
        stat_types: [change]
        chart_type: bar
        period: month
        days_to_show: 365

      - type: statistics-graph
        title: Geladene kWh pro Woche
        entities:
          - entity: sensor.byd_geladene_energie
            name: kWh
        stat_types: [change]
        chart_type: bar
        period: week
        days_to_show: 84

      - type: statistics-graph
        title: Geladene kWh pro Monat
        entities:
          - entity: sensor.byd_geladene_energie
            name: kWh
        stat_types: [change]
        chart_type: bar
        period: month
        days_to_show: 365

      - type: statistics-graph
        title: Ø Verbrauch laut Fahrzeug pro Woche
        entities:
          - entity: sensor.byd_verbrauch_letzte_50_km
            name: kWh/100 km
        stat_types: [mean]
        chart_type: bar
        period: week
        days_to_show: 84

      - type: statistics-graph
        title: Ø Verbrauch laut Fahrzeug pro Monat
        entities:
          - entity: sensor.byd_verbrauch_letzte_50_km
            name: kWh/100 km
        stat_types: [mean]
        chart_type: bar
        period: month
        days_to_show: 365
```

### Ø Verbrauch aus geladenen kWh im Dashboard (optional)

Die Diagramme oben können keine Werte durcheinander teilen. Den Verbrauch aus
geladener Energie ÷ km zeigt der Excel-Export für jeden Zeitraum. Wer ihn auch
im Dashboard für die laufende Woche und den laufenden Monat sehen will, legt
Zähler-Helfer (utility_meter) für km und kWh an und dazu zwei Template-Sensoren,
z. B. in `configuration.yaml`:

```yaml
utility_meter:
  byd_km_woche:
    source: sensor.byd_kilometerzahler
    cycle: weekly
  byd_km_monat:
    source: sensor.byd_kilometerzahler
    cycle: monthly
  byd_kwh_woche:
    source: sensor.byd_geladene_energie
    cycle: weekly
  byd_kwh_monat:
    source: sensor.byd_geladene_energie
    cycle: monthly

template:
  - sensor:
      - name: BYD Ø Verbrauch Woche
        unique_id: byd_verbrauch_woche
        unit_of_measurement: kWh/100km
        state_class: measurement
        state: >
          {% set km = states('sensor.byd_km_woche') | float(0) %}
          {% set kwh = states('sensor.byd_kwh_woche') | float(0) %}
          {{ (kwh / km * 100) | round(1) if km > 0 else none }}
      - name: BYD Ø Verbrauch Monat
        unique_id: byd_verbrauch_monat
        unit_of_measurement: kWh/100km
        state_class: measurement
        state: >
          {% set km = states('sensor.byd_km_monat') | float(0) %}
          {% set kwh = states('sensor.byd_kwh_monat') | float(0) %}
          {{ (kwh / km * 100) | round(1) if km > 0 else none }}
```

Diese Sensoren lassen sich dann als Kachel oder in einer `entities`-Karte in die
Ansicht „Statistiken“ aufnehmen.
