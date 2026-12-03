# HALO Hardware & Housing Redesign Roadmap

Dieses Dokument sammelt konstruktive Verbesserungen für die nächste Iteration des 3D-gedruckten HALO-Gehäuses und der Hardware-Integration auf Basis der praktischen Tests mit dem Raspberry Pi 5.

## 1. Thermomanagement & Belüftung
- **Befund:** In einem 1-Minuten-Aufnahme- und Extraktionstest erreichte der Raspberry Pi 5 im geschlossenen Gehäuse bis zu **85,9 °C** und ging ins aktive Thermal-Throttling (`0xe0006` / `0xe0008`).
- **Maßnahmen am Gehäuse:**
  - **Luftschlitze an sinnvollen Seiten** integrieren (kühler Lufteinlass seitlich/unten, Warmluftauslass oben bzw. seitlich direkt über dem Pi-5-SoC, Kamineffekt nutzen).
  - Einbauraum und Luftführung auf den **Raspberry Pi 5 Active Cooler** (oder einen kompakten 5 V-Lüfter) abstimmen, damit die SoC-Temperatur bei 30-Minuten-Walks unter ~75 °C bleibt.
  - Materialwahl beachten (PETG/ASA/ABS statt PLA, da PLA ab ~55–60 °C weich wird).

## 2. Thermalkamera-Aussparung (Thermal Master P2 Pro)
- **Maßnahmen am Gehäuse:**
  - **Aussparung für die Linse der Thermalkamera** passgenau anpassen, sodass das Sichtfeld (FOV) komplett frei bleibt und keine Abschattung am Rand entsteht.
  - Mechanische Führung und Zugentlastung für den USB-C-Stecker/Adapter der Thermalkamera vorsehen, damit es unterwegs zu keinen Wackelkontakten kommt.

## 3. Öffnungen über den Stereo-RGB-Kameras
- **Befund:** Die verwendeten **3D-gedruckten Kamera-Retainer sind breiter** als die regulären Standard-Kamera-Retainer.
- **Maßnahmen am Gehäuse:**
  - **Öffnungen/Aussparungen über beiden RGB-Kameras** entsprechend verbreitern und an die Außenkontur der 3D-gedruckten Retainer anpassen, damit beide Kameramodule spannungsfrei sitzen und reproduzierbar ausgerichtet bleiben (wichtig für Stereo-Kalibrierung und COLMAP/SfM).

## 4. Weitere Hardware-Hinweise (aus Feldtests)
- **Stromversorgung (mobil):** Der Pi 5 zieht unter Aufnahme-Last bis ~13–15 W Peak (~2,8–3,0 A bei 5 V). Standard-Powerbanks brechen am 5 V/3 A-Ausgang auf < 4,7 V ein. Für stabilen mobilen Betrieb empfiehlt sich ein **USB-PD-Trigger (15 V / 20 V) + 5 V / 5 A Buck-Converter** (oder eine Pi-5-kompatible 5 V / 5 A-USV) mit kurzem, dickem Kabel.
- **Lichtsensor (BH1750FVI mit Kosinus-Diffusor):** Läuft sauber getrennt vom BNO085 (Bus 1, Pins 1/3/5/6) auf Software-I²C Bus 3 (Pins 14/15/16/17 = GND, GPIO 22 SDA, GPIO 23 SCL, 3.3 V). Bei der nächsten Gehäuseversion kann der alte interne BH1750 entfernt und eine direkte Leitung zum BNO085 vorgesehen werden.
