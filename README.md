# Room Comfort Monitor

An ESP32 node that measures a study space with five low-cost sensors, turns the readings into a **0–100 study-comfort score**, names the biggest problem, and shows it live on a Streamlit dashboard.

EEE309 course project by **Ege Usuğ** and **Bora Görgün**. [Final presentation (PDF)](docs/EEE309_Final_Presentation.pdf)

![Dashboard showing a recorded room](docs/images/dashboard-room.jpg)

## Why

In exam weeks, students walk to the library or a study room and only then find out that it is full, noisy, dark or stuffy. This project measures those conditions without a camera and without recording audio: the microphone only gives a loudness level, and the radar cannot identify people.

## How it works

```mermaid
flowchart LR
    S["Sensors<br/>LD2410B, MQ135, LDR,<br/>DHT11, MAX4466"] --> E["ESP32<br/>filtering, radar activity,<br/>comfort score"]
    E -->|"Wi-Fi UDP, port 5005<br/>or USB serial, every 2 s"| D["Streamlit dashboard<br/>live view, recordings,<br/>comparison, calibration"]
    D -.->|"calibrated limits<br/>pasted into the sketch"| E
```

## Try it without hardware

The dashboard has a simulated data source, so no ESP32 is needed to look around.

```bash
python -m pip install -r requirements.txt
python -m streamlit run dashboard/app.py
```

In the sidebar, choose **DEMO (simulated data)** and press **Connect**.

## Hardware

| Module | Measures | ESP32 pin |
|---|---|---|
| HLK-LD2410B | Presence, movement energy, distance | GPIO17 (ESP32 RX, to radar TX), GPIO16 (ESP32 TX, to radar RX), GPIO4 (OUT) |
| MQ135 | Air quality (raw gas reading) | GPIO34 |
| LDR | Light (higher raw value = darker) | GPIO35 |
| MAX4466 | Noise (peak-to-peak level) | GPIO32 |
| DHT11 | Temperature and humidity | GPIO27 |

ESP32 ADC pins accept at most 3.3 V. If your MQ135 module is powered from 5 V, use a voltage divider on its analog output.

### Microphone power filter

The MAX4466 also amplifies noise on its supply line, so it is powered through a simple RC low-pass filter:

- **In series:** a 100 Ω resistor between the ESP32's 3.3 V pin and the MAX4466's VCC
- **In parallel, between VCC and GND:** a 220 µF electrolytic capacitor and a 100 nF ceramic capacitor (marked `104`), placed close to the module

```
ESP32 3.3V ──[100 Ω]──┬─────────┬── MAX4466 VCC
                      │ +       │
                    220 µF    100 nF
                      │ −       │
ESP32 GND ────────────┴─────────┴── MAX4466 GND

MAX4466 OUT ── GPIO32
```

The electrolytic capacitor is polarized: its positive (longer) leg goes to VCC and the striped leg to GND. Run the module's ground wire directly to an ESP32 GND pin.

## Setting up the ESP32

1. In the Arduino IDE, install the ESP32 board package and the libraries **DHT sensor library** and **Adafruit Unified Sensor**.
2. In `firmware/oda_konfor/`, copy `secrets.example.h` to `secrets.h` and enter your Wi-Fi details. The network must be 2.4 GHz.
3. Open `oda_konfor.ino`, select your board and port, and upload.
4. Start the dashboard on a computer on the same network, choose **Wi-Fi (UDP 5005)** and press **Connect**.

No shared network? Set `USE_ESP32_AP` to `true` in the sketch and connect the computer to the ESP32's own network, `OdaKonfor`. USB also works; close the Arduino Serial Monitor first, because it keeps the port busy.

The air score appears after the MQ135's 2-minute warm-up.

## Comfort score Table

The score is the weighted mean of six sub-scores. If a sensor gives no value, it is dropped and the remaining weights are rescaled.

| Sub-score | Weight | Full points | Zero points |
|---|---|---|---|
| Light | 35% | up to the good limit | from the bad limit |
| Noise | 30% | up to the good limit | from the bad limit |
| Temperature | 15% | 20–24 °C | 15 °C or below, 30 °C or above |
| Air quality | 10% | up to the good limit | from the bad limit |
| Humidity | 5% | 40–60% | 20% or below, 80% or above |
| Crowding | 5% | up to the good limit | from the bad limit |

Scores fall linearly in between. Overall labels: Excellent (85+), Good (70+), Fair (50+), Poor (30+), Very poor (below 30).

**Crowding** comes from a radar activity score, computed over 15-second windows:

```
0.4 × strong-movement %  +  0.4 × mean movement energy  +  0.2 × jump score
```

A strong movement has energy of at least 40. A jump is a target distance change of more than 75 cm, capped at 15 per window.

## Calibration

The good and bad limits depend on the sensors and wiring, so the **Calibration** tab derives them from recordings:

1. Record a good reference room (such as a library) and a bad one (such as a cafeteria).
2. The good limit is the 75th percentile of the good room; the bad limit is the median of the bad room.
3. Optionally check with a third room, whose score should fall between the two.
4. Save the limits, then paste the generated lines into the sketch.

Raw values are stored in every recording, so old recordings can be re-scored with new limits.

> The default limits are only starting points. Run the calibration with your own sensors and rooms before relying on the scores.

## Results

Two floors of the same building, recorded on 11 December 2026 and scored with uncalibrated default limits:

| | 2nd floor | 5th floor |
|---|---|---|
| **Comfort** | **54.7 (Fair)** | **56.1 (Fair)** |
| Air quality | 100 | 100 |
| Temperature | 63 | 85 |
| Humidity | 75 | 78 |
| Crowding | 71 | 60 |
| Light | 28 | 1 |
| Noise | 0 | 0 |
| Readings | 445 | 603 |

Because the limits were not calibrated, treat these as a demonstration of the system, not as a verdict on the rooms.

![Time series of comfort, temperature, humidity and noise](docs/images/dashboard-timeseries.jpg)

## Repository layout

```
firmware/oda_konfor/   ESP32 sketch and Wi-Fi settings template
dashboard/app.py       Streamlit dashboard
dashboard/veriler/     Recordings, one CSV per room (not committed)
docs/                  Presentation and screenshots
```

Code comments and some identifiers are in Turkish.

## Next steps

- Longer recordings during exam weeks
- A second node and more reference rooms
- A machine-learning model once enough labelled data exists
